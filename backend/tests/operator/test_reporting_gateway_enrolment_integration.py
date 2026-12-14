"""Staff console: enrol a bank on the AequorOS Reporting Gateway.

The bank never handles certificates or keys. The channel operator enrols it;
AequorOS creates the bank's client key and filing signature key in the vault,
and the gateway (faked here with the checks the real one makes) issues the
client and registers the key. It takes two administrators: one asks, another approves,
and only then is the gateway called. Enrolment is idempotent and audited twice: in the
operator log and in the bank's own audit trail.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs
from uuid import UUID

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_operator_settings, get_settings
from app.core.key_management.signing import generate_p256_key, private_key_pem, public_jwk
from app.models import AuditEvent, RegulatoryChannelConfig
from app.operator.api.reporting_gateway import get_reporting_gateway_transport
from app.operator.models import OperatorAuditLog, OperatorGatewayChangeRequest
from app.reporting.service import gateway_state
from app.reporting.service.channel_config import decrypt_channel_credentials
from tests.operator.conftest import (
    DEV_TOKEN,
    bank_id_for,
    operator_headers,
    provision_payload,
    second_admin_token,
    start_inspection,
)
from tests.support.factories.outbound import stub_public_dns

BASE_URL = "https://gateway.example.test"
#: Certificate validity is not what these tests exercise; a fixed clock keeps them deterministic.
ISSUED = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
OPERATOR_ID = "dev-operator-01"
_GATEWAY = "/operator/v1/tenants/{org_id}/banks/{bank_id}/reporting-gateway"
_CONTACT = {"role": "Head of Regulatory Reporting", "name": "Ama Mensah", "email": "a@b.test"}


def _certificate(
    subject_key: ec.EllipticCurvePrivateKey,
    common_name: str,
    issuer_key: ec.EllipticCurvePrivateKey | None = None,
) -> x509.Certificate:
    now = ISSUED
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Gateway CA")]))
        .public_key(subject_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .sign(issuer_key or subject_key, hashes.SHA256())
    )


def _pem(certificate: x509.Certificate) -> str:
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


@dataclass
class FakeGateway:
    """The operator API and token endpoint, verifying what the real gateway verifies."""

    operator_key: ec.EllipticCurvePrivateKey = field(default_factory=generate_p256_key)
    ca_key: ec.EllipticCurvePrivateKey = field(default_factory=generate_p256_key)
    receipt_key: ec.EllipticCurvePrivateKey = field(default_factory=generate_p256_key)
    refuse_operator: bool = False
    institutions: dict[str, dict[str, object]] = field(default_factory=dict)
    clients: dict[str, ec.EllipticCurvePublicKey] = field(default_factory=dict)
    signing_keys: dict[str, dict[str, object]] = field(default_factory=dict)
    issued_certificates: dict[str, str] = field(default_factory=dict)
    paths: list[str] = field(default_factory=list)
    #: The bank's own token requests are refused: its connection test fails.
    refuse_banks: bool = False
    suspended: set[str] = field(default_factory=set)
    revoked_clients: set[str] = field(default_factory=set)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(f"{request.method} {path}")
        if path == "/oauth/token":
            return self._token(request)
        if path == "/v1/.well-known/jwks.json":
            return httpx.Response(
                200, json={"keys": [public_jwk(self.receipt_key.public_key(), "gw-receipt")]}
            )
        assert request.headers["Authorization"] == "Bearer operator-token", path
        if request.method == "GET":
            return self._institution(path.removeprefix("/ops/api/institutions/"))
        return self._operator(path, cast(dict[str, object], json.loads(request.content)))

    def _institution(self, code: str) -> httpx.Response:
        record = self.institutions.get(code)
        if record is None:
            return httpx.Response(404, json={"code": "not_found"})
        return httpx.Response(
            200,
            json={
                "code": code,
                "name": record["name"],
                "type": record["type"],
                "status": "suspended" if code in self.suspended else "enrolled",
                "enrolled_at": "2026-11-21T12:00:00Z",
                "clients": [
                    {
                        "client_id": client_id,
                        "environment": "sandbox",
                        "certificate_not_after": "2027-11-21T12:00:00Z",
                        "revoked": client_id in self.revoked_clients,
                    }
                    for client_id in self.clients
                ],
                "signing_keys": [
                    {"kid": kid, "status": "active", "registered_at": "2026-11-21T12:00:00Z"}
                    for kid in self.signing_keys
                ],
            },
        )

    def _operator(self, path: str, body: dict[str, object]) -> httpx.Response:
        if path == "/ops/api/institutions":
            code = str(body["code"])
            existing = self.institutions.get(code)
            if existing is not None and existing["name"] != body["name"]:
                return httpx.Response(409, json={"code": "conflict"})
            self.institutions[code] = body
            return httpx.Response(200 if existing else 201, json={"code": code})
        if path.endswith("/clients"):
            return self._issue(path.split("/")[4], body)
        if path.endswith("/signing-keys"):
            return self._register_key(body)
        return httpx.Response(404, json={"code": "not_found"})

    def _register_key(self, body: dict[str, object]) -> httpx.Response:
        kid = str(body["kid"])
        jwk = cast(dict[str, object], body["public_jwk"])
        known = self.signing_keys.get(kid)
        if known is not None and known != jwk:
            return httpx.Response(409, json={"code": "conflict"})
        self.signing_keys[kid] = jwk
        return httpx.Response(200 if known else 201)

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        assertion = form["client_assertion"]
        issuer = str(jwt.decode(assertion, options={"verify_signature": False})["iss"])
        if issuer == OPERATOR_ID:
            if self.refuse_operator:
                return httpx.Response(401, json={"code": "invalid_client_assertion"})
            # The operator signs under the kid it is registered with.
            assert jwt.get_unverified_header(assertion)["kid"] == f"{OPERATOR_ID}-key"
            jwt.decode(
                assertion,
                self.operator_key.public_key(),
                algorithms=["ES256"],
                audience=f"{BASE_URL}/oauth/token",
            )
            assert form["scope"] == "ops:enrol"
            return httpx.Response(200, json={"access_token": "operator-token"})
        if self.refuse_banks:
            return httpx.Response(401, json={"code": "invalid_client_assertion"})
        public_key = self.clients[issuer]
        jwt.decode(assertion, public_key, algorithms=["ES256"], audience=f"{BASE_URL}/oauth/token")
        return httpx.Response(200, json={"access_token": "bank-token"})

    def _issue(self, code: str, body: dict[str, object]) -> httpx.Response:
        csr = x509.load_pem_x509_csr(str(body["csr_pem"]).encode())
        csr_key = csr.public_key()
        assert isinstance(csr_key, ec.EllipticCurvePublicKey)
        for client_id, known in self.clients.items():
            if known.public_numbers() == csr_key.public_numbers():
                return httpx.Response(
                    200,
                    json={
                        "client_id": client_id,
                        "certificate_pem": self.issued_certificates[client_id],
                    },
                )
        client_id = f"cl-{code}-{len(self.clients) + 1:02d}"
        certificate = (
            x509.CertificateBuilder()
            .subject_name(csr.subject)
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Gateway CA")]))
            .public_key(csr_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(ISSUED - timedelta(days=1))
            .not_valid_after(ISSUED + timedelta(days=365))
            .sign(self.ca_key, hashes.SHA256())
        )
        self.clients[client_id] = csr_key
        self.issued_certificates[client_id] = _pem(certificate)
        return httpx.Response(
            201, json={"client_id": client_id, "certificate_pem": _pem(certificate)}
        )


@pytest.fixture
def gateway(
    operator_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[FakeGateway]:
    fake = FakeGateway()
    directory = tmp_path / "operator"
    directory.mkdir()
    (directory / "client.key.pem").write_text(private_key_pem(fake.operator_key))
    (directory / "client.crt.pem").write_text(
        _pem(_certificate(fake.operator_key, OPERATOR_ID, fake.ca_key))
    )
    (directory / "operator.json").write_text(
        json.dumps(
            {
                "client_id": OPERATOR_ID,
                "kid": f"{OPERATOR_ID}-key",
                "key_file": "client.key.pem",
                "certificate_file": "client.crt.pem",
            }
        )
    )
    monkeypatch.setenv("REPORTING_GATEWAY_URL", BASE_URL)
    monkeypatch.setenv("REPORTING_GATEWAY_OPERATOR_DIR", str(directory))
    monkeypatch.setenv("REPORTING_GATEWAY_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("CREDENTIAL_VAULT_MASTER_KEY", "test-master-key-material")
    get_operator_settings.cache_clear()
    get_settings.cache_clear()
    stub_public_dns(monkeypatch, "gateway.example.test")
    app = cast(FastAPI, operator_client.app)
    app.dependency_overrides[get_reporting_gateway_transport] = lambda: httpx.MockTransport(fake)
    yield fake
    get_settings.cache_clear()


def _provision(client: TestClient, **overrides: object) -> tuple[str, str]:
    response = client.post(
        "/operator/v1/tenants", json=provision_payload(**overrides), headers=operator_headers()
    )
    body = cast(dict[str, object], response.json())
    assert body["succeeded"] is True, body
    org_id = str(body["organization_id"])
    # Enrolment writes into one tenant's configuration: staff need an active
    # session opened for changes to that bank, as for its encryption key.
    start_inspection(client, org_id)
    return org_id, str(body["bank_id"])


def _request(  # noqa: PLR0913 - one request and who makes it
    client: TestClient,
    org_id: str,
    bank_id: str,
    code: str | None = "0142",
    *,
    contacts: list[dict[str, str]] | None = None,
    token: str = DEV_TOKEN,
):
    """The first administrator asks for the enrolment."""
    return client.post(
        _GATEWAY.format(org_id=org_id, bank_id=bank_id) + "/enrolment-requests",
        json={
            "institution_code": code,
            "contacts": [_CONTACT] if contacts is None else contacts,
            "reason": "Onboarding the bank onto the gateway",
        },
        headers=operator_headers(token),
    )


def _request_id(response: Any) -> str:  # the test client's response
    body = cast(dict[str, object], response.json())
    return str(cast(dict[str, object], body["enrolment_request"])["id"])


def _approve(client: TestClient, org_id: str, bank_id: str, request_id: str):
    """A second administrator approves it, in their own session for this bank."""
    token = second_admin_token()
    start_inspection(client, org_id, token=token, bank_id=bank_id)
    return client.post(
        _GATEWAY.format(org_id=org_id, bank_id=bank_id)
        + f"/enrolment-requests/{request_id}/approve",
        json={},
        headers=operator_headers(token),
    )


def _enrol(client: TestClient, org_id: str, bank_id: str, code: str = "0142"):
    """Ask and approve; a refused request is returned as it is."""
    asked = _request(client, org_id, bank_id, code)
    if asked.status_code != 201:
        return asked
    return _approve(client, org_id, bank_id, _request_id(asked))


def _status(client: TestClient, org_id: str, bank_id: str) -> dict[str, object]:
    response = client.get(
        _GATEWAY.format(org_id=org_id, bank_id=bank_id), headers=operator_headers()
    )
    assert response.status_code == 200, response.text
    return cast(dict[str, object], response.json())


def _channel_row(db: Session, bank_id: str) -> RegulatoryChannelConfig:
    row = db.scalar(
        select(RegulatoryChannelConfig).where(
            RegulatoryChannelConfig.bank_id == bank_id,
            RegulatoryChannelConfig.channel == "reporting_gateway",
        )
    )
    assert row is not None
    return row


def test_enrolment_issues_the_client_registers_the_key_and_tests_the_connection(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)

    response = _enrol(operator_client, org_id, bank_id)

    assert response.status_code == 200, response.text
    body = cast(dict[str, object], response.json())
    assert body["enrolled"] is True
    assert body["institution_code"] == "0142"
    assert body["environment"] == "sandbox"
    assert body["client_id"] == "cl-0142-01"
    assert str(body["signing_kid"]).startswith("0142-sign-")
    assert body["last_connection_test_ok"] is True
    assert body["state"] == "active"
    assert gateway.institutions["0142"]["type"] == "universal_bank"
    assert list(gateway.signing_keys) == [body["signing_kid"]]

    row = _channel_row(operator_db, bank_id)
    assert "PRIVATE KEY" not in json.dumps(row.config)
    credentials = decrypt_channel_credentials(row) or {}
    assert set(credentials) == {"client_private_key_pem", "signing_private_key_pem"}
    assert row.config["signing_key"]["provider"] == "vault"

    operator_entry = operator_db.scalar(
        select(OperatorAuditLog).where(OperatorAuditLog.action == "reporting_gateway.enrolled")
    )
    assert operator_entry is not None
    assert operator_entry.detail["bank_id"] == bank_id
    assert operator_entry.operator_email == "second.admin@aequoros.com"
    assert operator_entry.detail["requested_by"] == "dev@aequoros.com"
    tenant_events = operator_db.scalars(
        select(AuditEvent).where(
            AuditEvent.organization_id == org_id,
            AuditEvent.event_type == "regulatory_channel_config.updated",
        )
    ).all()
    assert [event.details["action"] for event in tenant_events] == ["gateway_enrolled"]
    assert "PRIVATE KEY" not in json.dumps(tenant_events[0].details)


def test_repeating_an_enrolment_reuses_the_banks_keys_and_client(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    first = cast(dict[str, object], _enrol(operator_client, org_id, bank_id).json())
    credentials = decrypt_channel_credentials(_channel_row(operator_db, bank_id))

    second = _enrol(operator_client, org_id, bank_id)

    assert second.status_code == 200, second.text
    assert cast(dict[str, object], second.json())["client_id"] == first["client_id"]
    assert len(gateway.clients) == 1
    assert decrypt_channel_credentials(_channel_row(operator_db, bank_id)) == credentials


def test_enrolling_again_drops_a_local_gateways_certificate_forwarding(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    """A bank first enrolled on a local gateway must connect once enrolled on a deployed one."""
    org_id, bank_id = _provision(operator_client)
    assert _enrol(operator_client, org_id, bank_id).status_code == 200
    row = _channel_row(operator_db, bank_id)
    row.config = {**row.config, "forward_client_certificate": True}
    operator_db.commit()

    again = _enrol(operator_client, org_id, bank_id)

    assert again.status_code == 200, again.text
    assert cast(dict[str, object], again.json())["last_connection_test_ok"] is True
    operator_db.expire_all()
    assert "forward_client_certificate" not in _channel_row(operator_db, bank_id).config


def test_a_failed_enrolment_keeps_the_keys_for_the_retry_and_is_audited(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    gateway.refuse_operator = True

    refused = _enrol(operator_client, org_id, bank_id)

    assert refused.status_code == 502
    assert (
        refused.json()["error"]["message"]
        == "The gateway refused the operator client's credentials."
    )
    keys = decrypt_channel_credentials(_channel_row(operator_db, bank_id))
    assert keys is not None
    failure = operator_db.scalar(
        select(OperatorAuditLog).where(
            OperatorAuditLog.action == "reporting_gateway.enrolment_failed"
        )
    )
    assert failure is not None and failure.detail["outcome"] == "failure"

    # The request is open again, with the reason, for the approver to try once more.
    request = cast(
        dict[str, object], _status(operator_client, org_id, bank_id)["enrolment_request"]
    )
    assert request["status"] == "pending"
    assert request["last_error"] == "The gateway refused the operator client's credentials."

    gateway.refuse_operator = False
    retried = _approve(operator_client, org_id, bank_id, str(request["id"]))

    assert retried.status_code == 200, retried.text
    assert decrypt_channel_credentials(_channel_row(operator_db, bank_id)) == keys


def test_an_enrolled_bank_cannot_be_moved_to_another_institution_code(
    operator_client: TestClient, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    assert _enrol(operator_client, org_id, bank_id).status_code == 200

    moved = _enrol(operator_client, org_id, bank_id, code="0999")

    assert moved.status_code == 409
    assert "0999" not in gateway.institutions


def test_enrolment_needs_an_institution_code(
    operator_client: TestClient, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)

    response = _request(operator_client, org_id, bank_id, code=None)

    assert response.status_code == 422
    assert gateway.paths == []


def test_enrolment_needs_a_reporting_contact(
    operator_client: TestClient, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)

    response = _request(operator_client, org_id, bank_id, contacts=[])

    assert response.status_code == 422
    assert gateway.paths == []


def test_enrolment_refuses_a_bank_under_another_organization(
    operator_client: TestClient, gateway: FakeGateway
) -> None:
    _org_id, bank_id = _provision(operator_client)
    other_org, _other_bank = _provision(
        operator_client, organization_name="Other Holdings", bank_name="Other Bank"
    )

    response = _enrol(operator_client, other_org, bank_id)

    # The session is for the other organization's own bank, never this one.
    assert response.status_code == 403
    assert response.json()["error"]["details"]["code"] == "change_session_required"
    assert gateway.paths == []


def test_nobody_can_approve_their_own_enrolment_request(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    asked = _request(operator_client, org_id, bank_id)
    request = cast(dict[str, object], asked.json()["enrolment_request"])
    assert asked.status_code == 201
    assert request["can_approve"] is False
    assert gateway.paths == [], "asking must not reach the gateway"

    own = operator_client.post(
        _GATEWAY.format(org_id=org_id, bank_id=bank_id)
        + f"/enrolment-requests/{request['id']}/approve",
        json={},
        headers=operator_headers(),
    )

    assert own.status_code == 403
    assert "someone else must approve" in own.json()["error"]["message"]
    assert gateway.paths == []
    assert operator_db.scalar(select(RegulatoryChannelConfig)) is None


def test_the_database_refuses_an_approval_by_the_requester(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    _ = _request(operator_client, org_id, bank_id)
    row = operator_db.scalar(select(OperatorGatewayChangeRequest))
    assert row is not None

    row.status, row.decided_by = "approved", row.requested_by.upper()

    with pytest.raises(IntegrityError, match="two_people"):
        operator_db.flush()
    operator_db.rollback()


def test_a_decided_request_cannot_be_carried_out_again(
    operator_client: TestClient, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    request_id = _request_id(_request(operator_client, org_id, bank_id))
    assert _approve(operator_client, org_id, bank_id, request_id).status_code == 200
    calls = len([path for path in gateway.paths if path.startswith("POST /ops/")])

    again = _approve(operator_client, org_id, bank_id, request_id)

    assert again.status_code == 409
    assert len([path for path in gateway.paths if path.startswith("POST /ops/")]) == calls


def test_a_declined_request_is_never_carried_out(
    operator_client: TestClient, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    request_id = _request_id(_request(operator_client, org_id, bank_id))
    token = second_admin_token()
    start_inspection(operator_client, org_id, token=token, bank_id=bank_id)

    declined = operator_client.post(
        _GATEWAY.format(org_id=org_id, bank_id=bank_id)
        + f"/enrolment-requests/{request_id}/decline",
        json={"note": "The institution code is wrong"},
        headers=operator_headers(token),
    )

    assert declined.status_code == 200, declined.text
    assert declined.json()["enrolment_request"]["status"] == "declined"
    assert _approve(operator_client, org_id, bank_id, request_id).status_code == 409
    assert gateway.paths == []


def test_a_request_left_undecided_lapses_and_can_be_asked_for_again(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    request_id = _request_id(_request(operator_client, org_id, bank_id))
    assert _request(operator_client, org_id, bank_id).status_code == 409
    row = operator_db.get(OperatorGatewayChangeRequest, UUID(request_id))
    assert row is not None
    row.expires_at = row.requested_at
    operator_db.commit()

    lapsed = _approve(operator_client, org_id, bank_id, request_id)

    assert lapsed.status_code == 409
    assert "not decided in time" in lapsed.json()["error"]["message"]
    assert _request(operator_client, org_id, bank_id).status_code == 201
    assert gateway.paths == []


def test_a_read_only_session_cannot_change_the_enrolment(
    operator_client: TestClient, gateway: FakeGateway
) -> None:
    provisioned = operator_client.post(
        "/operator/v1/tenants", json=provision_payload(), headers=operator_headers()
    )
    org_id = str(provisioned.json()["organization_id"])
    bank_id = bank_id_for(operator_client, org_id)
    start_inspection(operator_client, org_id, access="read_only")

    assert _status(operator_client, org_id, bank_id)["state"] == "not_enrolled"
    base = _GATEWAY.format(org_id=org_id, bank_id=bank_id)
    refused = [
        _request(operator_client, org_id, bank_id),
        operator_client.post(f"{base}/connection-test", headers=operator_headers()),
        operator_client.post(
            f"{base}/certificate-renewal", json={"reason": "Renew"}, headers=operator_headers()
        ),
    ]

    assert [response.status_code for response in refused] == [403, 403, 403]
    assert {response.json()["error"]["details"]["code"] for response in refused} == {
        "change_session_required"
    }
    assert gateway.paths == []


def test_a_bank_whose_connection_test_failed_is_pending_until_one_passes(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    gateway.refuse_banks = True

    enrolled = _enrol(operator_client, org_id, bank_id)

    assert enrolled.status_code == 200, enrolled.text
    body = cast(dict[str, object], enrolled.json())
    assert body["state"] == "pending"
    assert body["connection_verified_at"] is None
    assert "cannot file yet" in str(body["message"])
    assert not gateway_state.can_file(_channel_row(operator_db, bank_id).config)

    gateway.refuse_banks = False
    tested = operator_client.post(
        _GATEWAY.format(org_id=org_id, bank_id=bank_id) + "/connection-test",
        headers=operator_headers(),
    )

    assert tested.status_code == 200, tested.text
    assert tested.json()["state"] == "active"
    operator_db.expire_all()
    assert gateway_state.can_file(_channel_row(operator_db, bank_id).config)

    # A later failure is shown, but a connection that has worked is not taken away.
    gateway.refuse_banks = True
    _ = operator_client.post(
        _GATEWAY.format(org_id=org_id, bank_id=bank_id) + "/connection-test",
        headers=operator_headers(),
    )
    after = _status(operator_client, org_id, bank_id)
    assert after["last_connection_test_ok"] is False
    assert after["state"] == "active"


def test_the_status_says_what_the_gateway_holds_not_what_was_recorded(
    operator_client: TestClient, operator_db: Session, gateway: FakeGateway
) -> None:
    org_id, bank_id = _provision(operator_client)
    assert _enrol(operator_client, org_id, bank_id).status_code == 200

    def state() -> object:
        return _status(operator_client, org_id, bank_id)["state"]

    assert state() == "active"
    gateway.suspended.add("0142")
    assert state() == "suspended"
    gateway.suspended.clear()
    gateway.revoked_clients.add("cl-0142-01")
    assert state() == "out_of_step"
    gateway.institutions.clear()
    assert state() == "not_on_gateway"
    gateway.refuse_operator = True
    assert state() == "unconfirmed"
    gateway.refuse_operator = False
    row = _channel_row(operator_db, bank_id)
    row.config = {**row.config, "api_base_url": "http://127.0.0.1:8200"}
    operator_db.commit()
    moved = _status(operator_client, org_id, bank_id)
    assert moved["state"] == "not_on_gateway"
    assert "http://127.0.0.1:8200" in str(moved["state_detail"])


@pytest.mark.freeze_time("2026-12-14T12:00:00+00:00")
def test_the_status_says_why_the_scheduled_renewal_does_not_cover_a_bank(
    operator_client: TestClient,
    operator_db: Session,
    gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_id, bank_id = _provision(operator_client)
    assert _enrol(operator_client, org_id, bank_id).status_code == 200

    def coverage(enabled: str) -> object:
        monkeypatch.setenv("REPORTING_GATEWAY_RENEWAL_ENABLED", enabled)
        get_operator_settings.cache_clear()
        return _status(operator_client, org_id, bank_id)["renewal_coverage"]

    assert coverage("false") == "switched_off"
    assert coverage("true") == "awaiting_first_check"
    row = _channel_row(operator_db, bank_id)
    original = dict(row.config)
    row.config = {
        **original,
        "certificate_renewal_check": {"checked_at": "2026-12-14T09:00:00+00:00"},
    }
    operator_db.commit()
    assert coverage("true") == "running"
    row.config = {**original, "certificate_renewal_check": {"checked_at": ISSUED.isoformat()}}
    operator_db.commit()
    assert coverage("true") == "overdue"
    row.config = {**original, "api_base_url": "http://127.0.0.1:8200"}
    operator_db.commit()
    assert coverage("true") == "other_gateway"


def test_enrolment_is_unavailable_until_the_gateway_is_configured(
    operator_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_id, bank_id = _provision(operator_client)
    monkeypatch.setenv("REPORTING_GATEWAY_URL", "")
    get_operator_settings.cache_clear()

    response = _enrol(operator_client, org_id, bank_id)

    assert response.status_code == 503
    message = response.json()["error"]["message"]
    assert "not connected to the reporting gateway" in message
    assert "REPORTING_GATEWAY" not in message  # setting names go to the log, not to staff


def test_enrolment_status_refuses_a_bank_under_another_organization(
    operator_client: TestClient,
) -> None:
    _org_id, bank_id = _provision(operator_client)
    other_org, _other_bank = _provision(
        operator_client, organization_name="Other Holdings", bank_name="Other Bank"
    )

    response = operator_client.get(
        f"/operator/v1/tenants/{other_org}/banks/{bank_id}/reporting-gateway",
        headers=operator_headers(),
    )

    assert response.status_code == 404


def test_an_unenrolled_bank_reads_as_not_enrolled(operator_client: TestClient) -> None:
    org_id, bank_id = _provision(operator_client)

    response = operator_client.get(
        f"/operator/v1/tenants/{org_id}/banks/{bank_id}/reporting-gateway",
        headers=operator_headers(),
    )

    assert response.status_code == 200
    body = cast(dict[str, object], response.json())
    assert body["enrolled"] is False
    assert body["client_id"] is None


def test_enrolment_needs_an_inspection_session_for_the_organization(
    operator_client: TestClient, gateway: FakeGateway
) -> None:
    response = operator_client.post(
        "/operator/v1/tenants", json=provision_payload(), headers=operator_headers()
    )
    body = cast(dict[str, object], response.json())

    refused = _enrol(operator_client, str(body["organization_id"]), str(body["bank_id"]))

    assert refused.status_code == 403
    assert gateway.paths == []
