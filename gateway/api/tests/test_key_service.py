# pyright: standard
"""Keys held in a key service (OpenBao or Vault Transit).

What is being protected: production never signs with a key that could leave the key
service, never carries on without it, and never loses the ability to verify what was
signed before the move or before a rotation.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.audit.chain import SYSTEM, append, verify
from app.core.clock import SettableClock
from app.core.settings import Settings
from app.db.models import AuditEntry, StaffAccount, StaffAuthenticator
from app.enrolment import create_ca
from app.enrolment.ca import (
    CA_NAME,
    DEVELOPMENT_CA_NAME,
    LocalCertificateAuthority,
    TransitCertificateAuthority,
    pem,
    self_signed_ca,
)
from app.keys import transit
from app.keys.__main__ import MOVED, complete_move, export_public
from app.keys.custody import KeyCustody, build_custody
from app.keys.jwk import verify_raw
from app.keys.provider import KeyConfigurationError, KeyServiceError
from tests.fake_transit import FakeTransit
from tests.harness import BSD2_LINES, START, Harness, make_harness
from tests.sign_in import enrol, make_account


@pytest.fixture
def fake() -> FakeTransit:
    return FakeTransit()


def _production(fake: FakeTransit, directory: Path, **overrides: Any) -> Settings:
    return Settings(
        env="production",
        base_url="https://gateway.example",
        **{**fake.settings(directory), **overrides},
    )


def _custody(fake: FakeTransit, directory: Path, **overrides: Any) -> KeyCustody:
    settings = _production(fake, directory, **overrides)
    return build_custody(settings, SettableClock(START), transport=fake.transport)


def _with_ca(fake: FakeTransit, directory: Path, **overrides: Any) -> KeyCustody:
    """Custody with the CA certificate made and configured, as a deployment has it."""
    first = _custody(fake, directory)
    assert isinstance(first.ca, TransitCertificateAuthority)
    certificate = self_signed_ca(
        first.ca.private_key(), name=CA_NAME, not_before=START - timedelta(days=1)
    )
    path = directory / "ca.crt.pem"
    path.write_text(pem(certificate))
    return _custody(fake, directory, transit_ca_certificate_file=path, **overrides)


def _harness(tmp: Path, keys_dir: Path, template: Path, custody: KeyCustody, **kw: Any) -> Harness:
    return make_harness(
        tmp, keys_dir, template, keys=custody.keys, ca=custody.ca, cipher=custody.cipher, **kw
    )


# --- configuration ------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"key_store": ""},
        {"key_store": "file"},
        {"transit_address": ""},
        {"transit_address": "http://keys.example:8200"},
        {"transit_address": "https://user:pass@keys.example"},
        {"transit_role_id_file": None},
        {"transit_secret_id_file": None},
        {"transit_ca_file": Path("/nonexistent/ca.pem")},
        {"transit_receipt_key": "gateway-receipt"},
        {"transit_audit_key": "../sys@1"},
        {"transit_audit_key": "gateway-receipt@1"},
        {"transit_mount": "../sys"},
        {"retired_keys_file": Path("/nonexistent/retired.json")},
    ],
)
def test_production_refuses_to_start_half_configured(
    fake: FakeTransit, tmp_path: Path, change: dict[str, Any]
) -> None:
    with pytest.raises(KeyConfigurationError):
        _custody(fake, tmp_path, **change)
    assert fake.requests == []


def test_sandbox_may_use_files_or_the_key_service(fake: FakeTransit, tmp_path: Path) -> None:
    assert Settings(env="sandbox").uses_local_keys
    assert not Settings(env="sandbox", key_store="transit").uses_local_keys
    assert not Settings(env="production", key_store="file").uses_local_keys
    # Plain http is for a development server only.
    settings = Settings(
        env="sandbox", **{**fake.settings(tmp_path), "transit_address": "http://127.0.0.1:8200"}
    )
    with pytest.raises(KeyConfigurationError):
        build_custody(settings, SettableClock(START))


# --- signing ------------------------------------------------------------------------


def test_a_filing_is_receipted_audited_and_verified_with_service_keys(
    fake: FakeTransit, tmp_path: Path, sqlite_template: Path
) -> None:
    custody = _with_ca(fake, tmp_path / "creds")
    harness = _harness(tmp_path, tmp_path / "no-files", sqlite_template, custody)
    harness.bootstrap(("BSD2",))
    bank = harness.enrol(supervisor="kowusu")
    filed = harness.post_filing(bank, harness.filing(bank, BSD2_LINES))
    assert filed.status_code in (200, 201, 202), filed.text
    kids = [k["kid"] for k in harness.client.get("/v1/.well-known/jwks.json").json()["keys"]]
    assert kids == ["gateway-receipt-v1"]
    with harness.ctx.db.session() as session:
        assert verify(session, harness.ctx.keys).intact
    # The bank's certificate chains to the CA whose key never left the service.
    x509.load_pem_x509_certificate(bank.certificate_pem.encode()).verify_directly_issued_by(
        custody.ca.certificate()
    )
    make_account(harness)
    enrol(harness)
    with harness.ctx.db.session() as session:
        stored = session.query(StaffAuthenticator).one().secret
    assert stored.startswith("vault:v1:")


@pytest.mark.parametrize("flag", ["exportable", "allow_plaintext_backup", "deletion_allowed"])
def test_a_key_that_could_leave_the_service_is_refused(
    fake: FakeTransit, tmp_path: Path, flag: str
) -> None:
    fake.keys["gateway-receipt"].flags[flag] = True
    with pytest.raises(KeyConfigurationError, match=flag):
        _custody(fake, tmp_path).keys.current("receipt")
    fake.keys["gateway-secrets"].flags[flag] = True
    with pytest.raises(KeyConfigurationError, match=flag):
        _custody(fake, tmp_path).cipher.encrypt(b"x", "a")


def test_a_wrong_key_type_or_missing_version_is_refused(fake: FakeTransit, tmp_path: Path) -> None:
    with pytest.raises(KeyConfigurationError, match="no version 7"):
        _custody(fake, tmp_path, transit_receipt_key="gateway-receipt@7").keys.current("receipt")
    with pytest.raises(KeyConfigurationError, match="ecdsa-p256"):
        _custody(fake, tmp_path, transit_receipt_key="gateway-secrets@1").keys.current("receipt")


def test_a_signature_that_does_not_verify_is_never_used(fake: FakeTransit, tmp_path: Path) -> None:
    key = _custody(fake, tmp_path).keys.current("receipt")
    fake.tamper = True
    with pytest.raises(KeyServiceError, match="does not verify"):
        key.sign(b"a receipt")


def test_secrets_are_bound_to_their_record(fake: FakeTransit, tmp_path: Path) -> None:
    cipher = _custody(fake, tmp_path).cipher
    sealed = cipher.encrypt(b"secret", "account-1")
    assert cipher.decrypt(sealed, "account-1") == b"secret"
    with pytest.raises(KeyServiceError):
        cipher.decrypt(sealed, "account-2")


# --- sign-in to the service ---------------------------------------------------------


def test_the_token_is_reused_renewed_and_replaced_when_revoked(
    fake: FakeTransit, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(transit.time, "monotonic", lambda: now[0])
    key = _custody(fake, tmp_path).keys.current("receipt")
    key.sign(b"1")
    key.sign(b"2")
    assert fake.sign_ins == 1
    now[0] += 41  # past two thirds of the 60-second lease
    key.sign(b"3")
    assert fake.sign_ins == 2
    fake.tokens.clear()
    key.sign(b"4")
    assert fake.sign_ins == 3
    # A replaced secret id is picked up from its file without a restart.
    fake.secret_id = "secret-2"
    fake.tokens.clear()
    with pytest.raises(KeyServiceError, match="sign-in"):
        key.sign(b"5")
    (tmp_path / "secret-id").write_text("secret-2")
    key.sign(b"6")


def test_errors_carry_no_credentials(fake: FakeTransit, tmp_path: Path) -> None:
    custody = _custody(fake, tmp_path)
    fake.secret_id = "changed"
    with pytest.raises(KeyServiceError) as refused:
        custody.keys.check()
    for private in ("role-1", "secret-1", "token-"):
        assert private not in str(refused.value)


# --- outages ------------------------------------------------------------------------


def _unreachable(fake: FakeTransit) -> None:
    fake.unreachable = True


def _sealed(fake: FakeTransit) -> None:
    fake.sealed = True


@pytest.mark.parametrize("outage", [_unreachable, _sealed])
def test_an_outage_stops_signing_and_readiness_but_not_verification(
    fake: FakeTransit,
    tmp_path: Path,
    sqlite_template: Path,
    monkeypatch: pytest.MonkeyPatch,
    outage: Callable[[FakeTransit], None],
) -> None:
    now = [1000.0]
    monkeypatch.setattr(transit.time, "monotonic", lambda: now[0])
    settings_dir = tmp_path / "creds"
    custody = _with_ca(fake, settings_dir)
    harness = _harness(
        tmp_path, tmp_path / "none", sqlite_template, custody, **fake.settings(settings_dir)
    )
    ready = harness.client.get("/health/ready")
    assert ready.status_code == 200, ready.text
    assert ready.json()["checks"] == {
        "database": "ok",
        "schema": ready.json()["checks"]["schema"],
        "keys": "ok",
        "certificate_authority": "ok",
        "secrets": "ok",
    }
    signed = custody.keys.current("receipt").sign(b"before")

    outage(fake)
    now[0] += 1000  # every cache has run out
    down = harness.client.get("/health/ready")
    assert down.status_code == 503
    assert down.json()["checks"]["keys"] == "unavailable"
    # What was signed still verifies from the public keys already known.
    key = custody.keys.find("receipt", "gateway-receipt-v1")
    assert key is not None
    assert verify_raw(key.public_key, b"before", signed)
    with pytest.raises(KeyServiceError):
        key.sign(b"during")
    # An action that has to be audited does not happen unaudited.
    with pytest.raises(KeyServiceError):
        make_account(harness)
    with harness.ctx.db.session() as session:
        assert session.query(StaffAccount).count() == 0


def test_a_request_during_an_outage_is_a_clean_503(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = harness.staff("internal-audit")

    def down(_purpose: str) -> Any:
        raise KeyServiceError("the key service is sealed at 10.0.0.9")

    monkeypatch.setattr(harness.ctx.keys, "current", down)
    monkeypatch.setattr(harness.app.state.staff_resolver, "key_for", lambda kid, alg: _public(keys))
    keys = harness.ctx.keys
    answer = harness.client.get("/portal/api/audit/export", headers=headers)
    assert answer.status_code == 503
    assert answer.headers["retry-after"] == "30"
    assert answer.json()["code"] == "service_unavailable"
    assert "10.0.0.9" not in answer.text


def _public(keys: Any) -> Any:
    return keys._load("dev-oidc-2026-q4", create=False).public_key


# --- rotation and retirement --------------------------------------------------------


def test_rotation_publishes_the_new_key_before_it_signs(fake: FakeTransit, tmp_path: Path) -> None:
    before = _custody(fake, tmp_path).keys
    old = before.current("receipt").sign(b"receipt")
    fake.keys["gateway-receipt"].rotate()
    published = _custody(fake, tmp_path).keys
    assert published.current("receipt").kid == "gateway-receipt-v1"
    assert [k.kid for k in published.public_keys("receipt")] == [
        "gateway-receipt-v1",
        "gateway-receipt-v2",
    ]
    after = _custody(fake, tmp_path, transit_receipt_key="gateway-receipt@2").keys
    assert after.current("receipt").kid == "gateway-receipt-v2"
    retired = after.find("receipt", "gateway-receipt-v1")
    assert retired is not None
    assert verify_raw(retired.public_key, b"receipt", old)


def test_moving_from_files_keeps_the_history_verifiable_and_the_authenticators(
    fake: FakeTransit, tmp_path: Path, sqlite_template: Path
) -> None:
    files = tmp_path / "files"
    before = make_harness(tmp_path / "app", files, sqlite_template)
    make_account(before)
    _, secret, _, _ = enrol(before)
    receipt = before.ctx.keys.current("receipt")
    signature = receipt.sign(b"an old receipt")
    document = export_public(before.ctx)
    assert '"d"' not in json.dumps(document)
    assert set(document) == {"receipt", "audit"}
    retired = tmp_path / "retired-keys.json"
    retired.write_text(json.dumps(document))

    custody = _with_ca(fake, tmp_path / "creds", retired_keys_file=retired)
    before.ctx.keys, before.ctx.cipher = custody.keys, custody.cipher
    with before.ctx.db.session() as session:
        append(
            session,
            before.ctx.keys,
            before.clock,
            actor=SYSTEM,
            category="system",
            action="after the move",
            object_type="test",
            object_ref="1",
        )
        result = verify(session, before.ctx.keys)
        assert result.intact, result
    found = before.ctx.keys.find("receipt", receipt.kid)
    assert found is not None
    assert verify_raw(found.public_key, b"an old receipt", signature)
    with pytest.raises(KeyConfigurationError, match="retired"):
        found.sign(b"new")
    assert "gateway-receipt-2026-q4" in {
        k["kid"] for k in before.client.get("/v1/.well-known/jwks.json").json()["keys"]
    }

    settings = _production(fake, tmp_path / "creds", keys_dir=files)
    before.ctx.ca = custody.ca
    assert complete_move(before.ctx, settings) == 1
    assert complete_move(before.ctx, settings) == 0
    with before.ctx.db.session() as session:
        entries = session.query(AuditEntry).filter(AuditEntry.action == MOVED).all()
        assert [entry.detail["authenticators"] for entry in entries] == [1]
    with before.ctx.db.session() as session:
        row = session.query(StaffAuthenticator).one()
        assert row.secret.startswith("vault:")
        assert before.ctx.cipher.decrypt(row.secret, row.subject) == secret


def test_without_the_retired_keys_old_entries_do_not_verify(
    fake: FakeTransit, tmp_path: Path, harness: Harness
) -> None:
    """Why the export comes before the switch."""
    make_account(harness)
    with harness.ctx.db.session() as session:
        assert not verify(session, _custody(fake, tmp_path).keys).intact


# --- the certificate authority ------------------------------------------------------


def test_the_ca_certificate_must_belong_to_the_service_key(
    fake: FakeTransit, tmp_path: Path
) -> None:
    custody = _custody(fake, tmp_path)
    with pytest.raises(KeyConfigurationError, match="create_ca"):
        custody.ca.certificate()
    other = self_signed_ca(ec.generate_private_key(ec.SECP256R1()), name=CA_NAME, not_before=START)
    (tmp_path / "other.pem").write_text(pem(other))
    wrong = _custody(fake, tmp_path, transit_ca_certificate_file=tmp_path / "other.pem")
    with pytest.raises(KeyConfigurationError, match="not for key"):
        wrong.ca.certificate()


def test_create_ca_prints_a_certificate_the_gateway_accepts(
    fake: FakeTransit,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _production(fake, tmp_path)
    monkeypatch.setattr(create_ca, "get_settings", lambda: settings)
    monkeypatch.setattr(
        create_ca,
        "build_custody",
        lambda chosen, clock: build_custody(chosen, clock, transport=fake.transport),
    )
    assert create_ca.main([]) == 0
    text = capsys.readouterr().out
    certificate = x509.load_pem_x509_certificate(text.encode())
    (name,) = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    assert name.value == "AequorOS Reporting Gateway client CA"
    path = tmp_path / "ca.pem"
    path.write_text(text)
    ready = _custody(fake, tmp_path, transit_ca_certificate_file=path)
    assert ready.ca.certificate() == certificate
    # Never a second one over the first.
    settings.transit_ca_certificate_file = path
    assert create_ca.main([]) == 2
    assert capsys.readouterr().out == ""


def test_only_local_and_test_cas_are_named_development(tmp_path: Path) -> None:
    clock = SettableClock(START)

    def name_of(env: str, directory: Path) -> str:
        settings = Settings(env=env, keys_dir=directory)  # type: ignore[arg-type]
        certificate = build_custody(settings, clock).ca.certificate()
        return str(certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value)

    assert name_of("local", tmp_path / "local") == DEVELOPMENT_CA_NAME
    assert name_of("sandbox", tmp_path / "sandbox") == CA_NAME
    # One that exists keeps the name every issued certificate carries as its issuer.
    LocalCertificateAuthority(tmp_path / "old" / "ca", clock).certificate()
    assert name_of("sandbox", tmp_path / "old") == DEVELOPMENT_CA_NAME


# --- a real server ------------------------------------------------------------------


def test_the_same_provider_against_a_real_openbao(tmp_path: Path) -> None:
    """The contract the fake stands in for. Needs a disposable dev server."""
    address = os.environ.get("GATEWAY_TEST_OPENBAO_ADDR")
    root = os.environ.get("GATEWAY_TEST_OPENBAO_TOKEN")
    if not address or not root:
        pytest.skip("GATEWAY_TEST_OPENBAO_ADDR and GATEWAY_TEST_OPENBAO_TOKEN are not set")
    mark = uuid.uuid4().hex[:8]
    mount, approle = f"gateway-{mark}", f"approle-{mark}"
    admin = httpx.Client(base_url=f"{address}/v1/", headers={"X-Vault-Token": root})

    def post(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        answer = admin.post(path, json=body or {})
        assert answer.status_code in (200, 204), (path, answer.text)
        return answer.json() if answer.content else {}

    post(f"sys/mounts/{mount}", {"type": "transit"})
    for name in ("gateway-receipt", "gateway-audit", "gateway-idp", "gateway-client-ca"):
        post(f"{mount}/keys/{name}", {"type": "ecdsa-p256"})
    post(f"{mount}/keys/gateway-secrets", {"type": "aes256-gcm96"})
    # The least-privilege policy of deploy/README.md.
    readme = Path(__file__).resolve().parents[2] / "deploy" / "README.md"
    policy = readme.read_text().split("```hcl\n", 1)[1].split("```", 1)[0]
    post(f"sys/policies/acl/{mount}", {"policy": policy.replace('"transit/', f'"{mount}/')})
    post(f"sys/auth/{approle}", {"type": "approle"})
    post(f"auth/{approle}/role/gateway", {"token_policies": [mount], "token_ttl": "10m"})
    role_id = admin.get(f"auth/{approle}/role/gateway/role-id").json()["data"]["role_id"]
    secret_id = post(f"auth/{approle}/role/gateway/secret-id")["data"]["secret_id"]
    (tmp_path / "role").write_text(role_id)
    (tmp_path / "secret").write_text(secret_id)

    def custody(**overrides: Any) -> KeyCustody:
        settings = Settings(
            env="test",
            key_store="transit",
            transit_address=address,
            transit_mount=mount,
            transit_approle_mount=approle,
            transit_role_id_file=tmp_path / "role",
            transit_secret_id_file=tmp_path / "secret",
            **overrides,
        )
        return build_custody(settings, SettableClock(START))

    first = custody()
    first.keys.check()
    first.cipher.check()
    with pytest.raises(KeyServiceError):
        first.cipher.decrypt(first.cipher.encrypt(b"s", "a"), "b")
    assert isinstance(first.ca, TransitCertificateAuthority)
    certificate = self_signed_ca(first.ca.private_key(), name=CA_NAME, not_before=START)
    certificate.verify_directly_issued_by(certificate)
    (tmp_path / "ca.pem").write_text(pem(certificate))

    old = first.keys.current("receipt").sign(b"receipt")
    post(f"{mount}/keys/gateway-receipt/rotate")
    second = custody(
        transit_receipt_key="gateway-receipt@2", transit_ca_certificate_file=tmp_path / "ca.pem"
    )
    second.keys.check()
    retired = second.keys.find("receipt", "gateway-receipt-v1")
    assert retired is not None
    assert verify_raw(retired.public_key, b"receipt", old)
    key = ec.generate_private_key(ec.SECP256R1())
    issued = second.ca.issue(
        key.public_key(),
        common_name="client",
        organisation="Northgate",
        not_before=START,
        not_after=START + timedelta(days=1),
    )
    issued.verify_directly_issued_by(certificate)
    assert isinstance(issued.signature_hash_algorithm, hashes.SHA256)
    assert issued.public_bytes(serialization.Encoding.PEM)
    # The gateway's role can use its keys and change none of them.
    token = admin.post(
        f"auth/{approle}/login", json={"role_id": role_id, "secret_id": secret_id}
    ).json()["auth"]["client_token"]
    as_gateway = httpx.Client(base_url=f"{address}/v1/", headers={"X-Vault-Token": token})
    assert as_gateway.post(f"{mount}/keys/gateway-receipt/rotate").status_code == 403
    assert as_gateway.delete(f"{mount}/keys/gateway-receipt").status_code == 403
    assert as_gateway.get(f"{mount}/export/signing-key/gateway-receipt").status_code == 403
