"""Hermetic fixtures for the operator control-plane suite.

Builds on the root conftest's env guards (blank DATABASE_URL, APP_ENV=test)
and adds the operator-specific ones: dev-token auth ON (that is what is
under test locally), OIDC unset, KMS off — plus a fake S3 client so the
provisioning saga runs the REAL ``provision_institution`` code path with
zero network.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from typing import Any

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

import app.operator.deps as operator_deps
import app.operator.features.auth as operator_auth_feature
from app.core.config import get_operator_settings
from app.core.key_management import registry
from app.core.key_management.local import LocalKeyProvider
from app.core.key_management.types import KeyReference
from app.models import InstitutionType, Jurisdiction, OperatorUser, RegulatoryParameter
from app.operator.features.provision import get_provisioning_clients
from app.operator.main import create_operator_app
from app.operator.schemas import TenantRead
from app.operator.services import operator_auth
from app.operator.services.tenant_provisioning import ProvisioningClients
from app.policy.service.regulatory_parameters import seed_rows as _regparam_seed_rows
from app.storage.config import StorageEngineSettings
from tests.conftest import (
    _LazyTestApp,
    _rollback_sessionmaker_lifecycle,
    _TestDatabase,
    build_test_database,
    sqlite_database_url,
)

BANK_KEY = KeyReference(
    "aws_kms", "arn:aws:kms:us-east-1:123456789012:key/bank-test-key", "us-east-1", "123456789012"
)


DEV_TOKEN = "operator-dev-token-for-tests"
# ≥32 bytes: PyJWT warns below the RFC 7518 minimum for HS256.
OPERATOR_JWT_SECRET = "operator-jwt-secret-for-tests-0123456789abcdef"


def operator_headers(token: str = DEV_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def provision_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "organization_name": "Test Bancorp Holdings",
        "bank_name": "Test Commercial Bank",
        "license_type": "universal_bank",
        "institution_type": "universal_bank",
        "jurisdiction_code": "GH",
        "currency": "GHS",
        "admin_email": "admin@testbank.example",
        "admin_full_name": "Ama Mensah",
        "encryption_key": {
            "provider": "aws_kms",
            "key_id": BANK_KEY.key_id,
            "region": BANK_KEY.region,
            "owner_account": BANK_KEY.owner_account,
        },
    }
    payload.update(overrides)
    return payload


def bank_id_for(client: TestClient, organization_id: str, *, token: str = DEV_TOKEN) -> str:
    """The organization's bank — the institution an inspection session examines.

    Resolved through the operator's own tenant read rather than assumed, so a
    test never invents an institution the saga did not provision."""
    response = client.get(
        f"/operator/v1/tenants/{organization_id}", headers=operator_headers(token)
    )
    assert response.status_code == 200, response.text
    bank_id = TenantRead.model_validate_json(response.text).bank_id
    assert bank_id, "a provisioned tenant has a bank"
    return bank_id


def start_inspection(  # noqa: PLR0913 - one argument per session attribute
    client: TestClient,
    organization_id: str,
    *,
    mode: str = "consent",
    token: str = DEV_TOKEN,
    bank_id: str | None = None,
    access: str = "changes",
) -> str:
    """Open an ACTIVE Tenant Inspector session and return its session_id.

    Opened for changes unless a test asks for a read-only one, so that tests of a
    write reach the write; the read-only refusal has its own tests.

    The deep per-tenant read endpoints are gated on such a session; tests that
    exercise a 200 read open one first through this helper. The session is bound
    to the organization's bank — the institution it examines — unless a test
    names another one explicitly."""
    response = client.post(
        "/operator/v1/inspector/sessions",
        json={
            "support_reference": "SUP-TEST",
            "organization_id": organization_id,
            "bank_id": bank_id or bank_id_for(client, organization_id, token=token),
            "reason": "test inspection",
            "mode": mode,
            "access": access,
        },
        headers=operator_headers(token),
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


SECOND_ADMIN = "second.admin@aequoros.com"


def second_admin_token() -> str:
    """A bearer for a second administrator: two-person changes need one to approve."""
    with operator_deps.get_operator_sessionmaker()() as db:
        if db.scalar(select(OperatorUser).where(OperatorUser.email == SECOND_ADMIN)) is None:
            db.add(
                OperatorUser(
                    email=SECOND_ADMIN,
                    display_name="Second Administrator",
                    role="operator_admin",
                    is_active=True,
                )
            )
            db.commit()
    token, _expires = operator_auth.mint_operator_token(
        email=SECOND_ADMIN, role="operator_admin", secret=OPERATOR_JWT_SECRET
    )
    return token


def fake_storage_settings() -> StorageEngineSettings:
    """Explicit settings, .env loading disabled — a developer's local S3
    values can never leak into the fake-client tests."""
    return StorageEngineSettings(
        _env_file=None,  # type: ignore[call-arg] - pydantic-settings init kwarg
        STORAGE_BACKEND="minio",
        STORAGE_ENV="dev",
        S3_ENDPOINT="http://fake-s3.test:9000",
        S3_REGION="us-east-1",
        S3_ACCESS_KEY="fake-access",
        S3_SECRET_KEY="fake-secret",
    )


class FakeS3Client:
    """The handful of S3 calls ``provision_institution`` + the saga make.

    ``fail_on`` injects a deterministic failure at one operation so rollback
    behavior is testable without a flaky backend.
    """

    def __init__(self, *, fail_on: str | None = None) -> None:
        self.buckets: dict[str, dict[str, bytes]] = {}
        self.versioned: set[str] = set()
        self.lifecycles: dict[str, Any] = {}
        self.encryption: dict[str, Any] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_on = fail_on

    def _record(self, operation: str, bucket: str) -> None:
        self.calls.append((operation, bucket))
        if self.fail_on == operation:
            raise ClientError(
                {"Error": {"Code": "InternalError", "Message": f"injected {operation} failure"}},
                operation,
            )

    def head_bucket(self, *, Bucket: str) -> None:  # noqa: N803 - boto3 API shape
        self._record("head_bucket", Bucket)
        if Bucket not in self.buckets:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket")

    def create_bucket(self, *, Bucket: str, **kwargs: Any) -> None:  # noqa: N803
        self._record("create_bucket", Bucket)
        self.buckets[Bucket] = {}
        self.lifecycles.setdefault("__create_kwargs__", {})[Bucket] = kwargs

    def put_bucket_versioning(self, *, Bucket: str, **_: Any) -> None:  # noqa: N803
        self._record("put_bucket_versioning", Bucket)
        self.versioned.add(Bucket)

    def put_bucket_lifecycle_configuration(  # noqa: N803
        self, *, Bucket: str, LifecycleConfiguration: Any
    ) -> None:
        self._record("put_bucket_lifecycle_configuration", Bucket)
        self.lifecycles[Bucket] = LifecycleConfiguration

    def put_bucket_encryption(  # noqa: N803
        self, *, Bucket: str, ServerSideEncryptionConfiguration: Any
    ) -> None:
        self._record("put_bucket_encryption", Bucket)
        self.encryption[Bucket] = ServerSideEncryptionConfiguration

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803
        self._record("put_object", Bucket)
        self.buckets[Bucket][Key] = Body

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        self._record("get_object", Bucket)
        return {"Body": io.BytesIO(self.buckets[Bucket][Key])}

    def delete_object(self, *, Bucket: str, Key: str) -> None:  # noqa: N803
        self._record("delete_object", Bucket)
        self.buckets[Bucket].pop(Key, None)

    def delete_bucket(self, *, Bucket: str) -> None:  # noqa: N803
        self._record("delete_bucket", Bucket)
        if self.buckets.get(Bucket):
            raise ClientError(
                {"Error": {"Code": "BucketNotEmpty", "Message": "not empty"}}, "DeleteBucket"
            )
        self.buckets.pop(Bucket, None)


@pytest.fixture(autouse=True)
def operator_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin every OPERATOR_* setting so a developer's .env cannot leak in
    (same discipline as the root conftest's guards)."""
    monkeypatch.setenv("OPERATOR_DEV_AUTH_ENABLED", "1")
    monkeypatch.setenv("OPERATOR_DEV_TOKEN", DEV_TOKEN)
    monkeypatch.setenv("OPERATOR_DEV_EMAIL", "dev@aequoros.com")
    monkeypatch.setenv("OPERATOR_CORS_ORIGINS", "")
    monkeypatch.setenv("OPERATOR_DATABASE_URL", "")
    monkeypatch.setenv("OPERATOR_JWT_SECRET", OPERATOR_JWT_SECRET)
    monkeypatch.setenv("OPERATOR_OIDC_ISSUER", "")
    monkeypatch.setenv("OPERATOR_OIDC_CLIENT_ID", "")
    monkeypatch.setenv("OPERATOR_OIDC_ALLOWED_DOMAIN", "aequoros.com")
    monkeypatch.setenv("OPERATOR_OIDC_ALLOWED_GROUPS", "[]")
    monkeypatch.setenv("OPERATOR_GOOGLE_CREDENTIALS_FILE", "")
    monkeypatch.setenv("OPERATOR_GOOGLE_DELEGATED_ADMIN", "")
    monkeypatch.setenv("OPERATOR_GOOGLE_REQUIRE_2SV", "false")
    monkeypatch.setenv("OPERATOR_OIDC_GOOGLE_POLICY_TEST_MODE", "false")
    monkeypatch.setenv("OPERATOR_OIDC_SESSION_MAX_AGE_SECONDS", "0")
    monkeypatch.setenv("OPERATOR_PORT", "8100")
    monkeypatch.setenv("REPORTING_GATEWAY_URL", "")
    monkeypatch.setenv("REPORTING_GATEWAY_OPERATOR_DIR", "")
    monkeypatch.setenv("REPORTING_GATEWAY_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("REPORTING_GATEWAY_FORWARD_CLIENT_CERTIFICATE", "false")
    get_operator_settings.cache_clear()
    # The login throttle is process-global by design — never let one test's
    # failures lock a later test out.
    operator_auth.reset_login_throttle()
    yield
    operator_auth.reset_login_throttle()
    get_operator_settings.cache_clear()


# The institution-type registry (docs/sdi.md §1) — the operator suite builds
# the schema with create_all (no seed migration runs), so provisioning
# validation and the ``banks.institution_type`` FK need these reference rows.
# Mirrors migration 202608190018.
_OP_BANK_MODULES = [
    "command_center",
    "risk",
    "alerts",
    "liquidity",
    "capital",
    "regulatory_reporting",
    "data_engine",
    "institution",
    "reports",
    "settings",
    "irrbb",
    "behavioral",
    "forecasting",
    "ftp",
    "fx",
    "markets",
    "positions",
]
_OP_SDI_MODULES = [
    "command_center",
    "risk",
    "alerts",
    "liquidity",
    "capital",
    "regulatory_reporting",
    "data_engine",
    "institution",
    "reports",
    "settings",
]
_OP_INSTITUTION_TYPE_SEED = [
    ("universal_bank", "Universal Bank", "bank", "bsd", "crd", 20, 25, False, _OP_BANK_MODULES),
    ("savings_and_loans", "Savings & Loans", "sdi", "sdi", "s29", 15, 25, True, _OP_SDI_MODULES),
    ("finance_house", "Finance House", "sdi", "sdi", "s29", 15, 25, True, _OP_SDI_MODULES),
    (
        "rural_community_bank",
        "Rural & Community Bank",
        "sdi",
        "sdi",
        "s29",
        15,
        25,
        True,
        _OP_SDI_MODULES,
    ),
    (
        "microfinance_bank",
        "Microfinance Institution",
        "sdi",
        "sdi",
        "s29",
        15,
        25,
        True,
        _OP_SDI_MODULES,
    ),
    (
        "financial_holding_company",
        "Financial Holding Company",
        "bank",
        "bsd",
        "crd",
        20,
        25,
        False,
        _OP_BANK_MODULES,
    ),
    (
        "other_rfi",
        "Other Regulated Financial Institution",
        "sdi",
        "sdi",
        "s29",
        15,
        25,
        True,
        _OP_SDI_MODULES,
    ),
]


def _seed_jurisdictions(engine: Engine) -> None:
    with Session(engine) as session:
        session.add_all(
            [
                InstitutionType(
                    type_code=code,
                    display_name=display_name,
                    institution_class=institution_class,
                    return_family=return_family,
                    capital_regime=capital_regime,
                    large_exposure_limit_pct=large_exposure,
                    single_obligor_limit_pct=single_obligor,
                    liquidity_binding=liquidity_binding,
                    default_modules=modules,
                )
                for (
                    code,
                    display_name,
                    institution_class,
                    return_family,
                    capital_regime,
                    large_exposure,
                    single_obligor,
                    liquidity_binding,
                    modules,
                ) in _OP_INSTITUTION_TYPE_SEED
            ]
        )
        session.add_all(
            [
                Jurisdiction(
                    code="GH",
                    country_name="Ghana",
                    currency_code="GHS",
                    currency_name="Ghana Cedi",
                    locale="en-GH",
                    central_bank_name="Bank of Ghana",
                    regulator_short="BoG",
                    sovereign_rating_issuer="GHANA_SOVEREIGN",
                    submission_portal="ORASS",
                    timezone="Africa/Accra",
                ),
                Jurisdiction(
                    code="NG",
                    country_name="Nigeria",
                    currency_code="NGN",
                    currency_name="Nigerian Naira",
                    locale="en-NG",
                    central_bank_name="Central Bank of Nigeria",
                    regulator_short="CBN",
                    sovereign_rating_issuer="NIGERIA_SOVEREIGN",
                    submission_portal=None,
                    timezone="Africa/Lagos",
                ),
            ]
        )
        # The regulatory-parameter control plane, seeded from the same catalogue
        # the migration uses (SDI Phase C) so operator tests see the real grid.
        session.add_all(RegulatoryParameter(**row) for row in _regparam_seed_rows())
        session.commit()


@pytest.fixture
def fake_s3() -> FakeS3Client:
    return FakeS3Client()


@pytest.fixture(scope="session")
def _operator_test_database(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[_TestDatabase]:
    """The operator schema, built on SQLite once per pytest process.

    Separate from the tenant suite's shared database on purpose: that one
    carries two demo tenants, and the operator tests assert over exactly the
    institutions they provision themselves.
    """
    with build_test_database(
        sqlite_database_url(tmp_path_factory, "operator"), seed=_seed_jurisdictions
    ) as database:
        yield database


@pytest.fixture
def _operator_bound_sessionmaker(
    _operator_test_database: _TestDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[sessionmaker]:
    """Bind one test to a connection whose outer transaction is never committed.

    The operator app resolves its own sessionmaker (``get_operator_sessionmaker``,
    imported by name into the sign-in feature), so it is redirected here on top
    of the shared lifecycle's redirection of ``app.db.session``. Every request
    commit becomes a savepoint release and the test's writes vanish at teardown
    — the same isolation the tenant API's ``db_client`` has.
    """
    with _rollback_sessionmaker_lifecycle(_operator_test_database, monkeypatch) as maker:
        monkeypatch.setattr(operator_deps, "get_operator_sessionmaker", lambda: maker)
        monkeypatch.setattr(operator_auth_feature, "get_operator_sessionmaker", lambda: maker)
        yield maker


@pytest.fixture(scope="session")
def _shared_operator_app() -> _LazyTestApp:
    """Build the operator app once per process, inside the first test's environment."""
    return _LazyTestApp(create_operator_app)


@pytest.fixture
def operator_client(
    _operator_bound_sessionmaker: sessionmaker,
    _shared_operator_app: _LazyTestApp,
    fake_s3: FakeS3Client,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    """Operator app over the rollback-isolated database with the fake S3 injected."""
    _ = _operator_bound_sessionmaker
    app = _shared_operator_app.get()
    keys = LocalKeyProvider()
    keys.add_key(BANK_KEY)

    def providers(_name: str) -> LocalKeyProvider:
        return keys

    # Field reads/writes must use the same synthetic hierarchy as provisioning.
    monkeypatch.setattr(registry, "provider_for", providers)
    app.dependency_overrides[get_provisioning_clients] = lambda: ProvisioningClients(
        s3_client=fake_s3,
        storage_settings=fake_storage_settings(),
        key_providers=providers,
    )
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def operator_db(
    operator_client: TestClient, _operator_bound_sessionmaker: sessionmaker
) -> Iterator[Session]:
    """A session sharing the operator client's transaction."""
    _ = operator_client
    session = _operator_bound_sessionmaker()
    try:
        yield session
    finally:
        session.close()
