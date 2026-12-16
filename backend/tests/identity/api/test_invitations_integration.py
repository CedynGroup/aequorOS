"""Inviting people into an organization that signs in through AequorOS identity."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.authorization import (
    InstitutionScope,
    ModuleScope,
    PrincipalType,
    RoleBundle,
    SensitivityScope,
)
from app.core.config import IdentitySettings, get_settings
from app.db.session import get_sessionmaker
from app.identity.models.sso_connection import SsoConnection
from app.identity.service import authorization, invitations
from app.identity.service.identity_service import IdentityServiceError, IdentityUser
from app.models import AuditEvent, AuthorizationBinding, User
from tests.support.helpers import ORG_1, USER_1, headers

ISSUER = "https://id.example.test/realms/aequoros"
CLIENT_ID = "aequoros-bank-or-dem00001"
BANK_APP = "https://bank.example.test"
INVITEE = "ama.mensah@bank.example"


@dataclass
class FakeIdentity:
    """Records what AequorOS asked the identity service to do."""

    existing: dict[str, IdentityUser] = field(default_factory=dict)
    created: list[str] = field(default_factory=list)
    emails: list[tuple[str, str, str]] = field(default_factory=list)
    fail: bool = False

    def __call__(self, _settings: IdentitySettings) -> FakeIdentity:
        return self

    def find_user(self, email: str) -> IdentityUser | None:
        if self.fail:
            raise IdentityServiceError("The identity service could not be reached.")
        return self.existing.get(email)

    def create_user(self, email: str, *, first_name: str, last_name: str) -> IdentityUser:
        del first_name, last_name
        self.created.append(email)
        user = IdentityUser(id=f"kc-{len(self.created)}", email=email, has_password=False)
        self.existing[email] = user
        return user

    def send_setup_email(self, user: IdentityUser, *, client_id: str, redirect_uri: str) -> None:
        self.emails.append((user.email, client_id, redirect_uri))

    def close(self) -> None:
        return None


def _session() -> Session:
    session = get_sessionmaker()()
    session.info["organization_id"] = ORG_1
    return session


def _owner_headers() -> dict[str, str]:
    return headers(roles=("account_admin",), authorization_version=2)


@pytest.fixture
def identity(monkeypatch: pytest.MonkeyPatch) -> FakeIdentity:
    monkeypatch.setenv("IDENTITY_BASE_URL", "https://id.example.test")
    monkeypatch.setenv("IDENTITY_REALM", "aequoros")
    monkeypatch.setenv("IDENTITY_ADMIN_CLIENT_SECRET", "synthetic-admin-client-secret")
    monkeypatch.setenv("BANK_APP_BASE_URL", BANK_APP)
    get_settings.cache_clear()
    fake = FakeIdentity()
    monkeypatch.setattr(invitations, "IdentityService", fake)
    return fake


@pytest.fixture
def owner_client(db_client: TestClient) -> TestClient:
    with _session() as db:
        owner = db.get(User, USER_1)
        assert owner is not None
        authorization.create_role_binding(
            db,
            organization_id=ORG_1,
            principal_user_id=owner.id,
            principal_type=PrincipalType.HUMAN,
            role_bundle=RoleBundle.ORG_OWNER,
            scope=authorization.BindingScope(
                InstitutionScope.ORGANIZATION, None, ModuleScope.ACCOUNT, SensitivityScope.ALL
            ),
            grantor=authorization.GrantorRef(authorization.GrantorType.SYSTEM, "test-suite"),
            reason="explicit owner authority for invitation tests",
        )
    return db_client


def _connect(*, issuer: str = ISSUER, domains: list[str] | None = None) -> None:
    with _session() as db:
        db.add(
            SsoConnection(
                organization_id=ORG_1,
                issuer=issuer,
                client_id=CLIENT_ID,
                allowed_email_domains=["bank.example"] if domains is None else domains,
                enabled=True,
            )
        )
        db.commit()


def _invite(client: TestClient, email: str = INVITEE) -> tuple[int, dict[str, object]]:
    response = client.post(
        "/api/v1/organization/members/invitations",
        headers=_owner_headers(),
        json={"email": email, "display_name": "Ama Mensah"},
    )
    return response.status_code, response.json()


def test_invitation_creates_an_invited_member_and_emails_a_setup_link(
    owner_client: TestClient, identity: FakeIdentity
) -> None:
    _connect()
    status, body = _invite(owner_client, "Ama.Mensah@Bank.Example")
    assert status == 201, body
    assert body["outcome"] == "email_sent"
    assert identity.created == [INVITEE]
    assert identity.emails == [(INVITEE, CLIENT_ID, f"{BANK_APP}/login?organization={ORG_1}")]

    with _session() as db:
        user = db.scalar(select(User).where(User.email == INVITEE))
        assert user is not None
        assert (user.is_active, user.auth_provider, user.sso_subject) == (True, "oidc", None)
        bindings = db.scalars(
            select(AuthorizationBinding).where(AuthorizationBinding.principal_user_id == user.id)
        ).all()
        # Baseline membership only: an invitation grants no authority.
        assert [binding.role_bundle for binding in bindings] == [RoleBundle.MEMBER.value]
        events = db.scalars(
            select(AuditEvent.event_type).where(AuditEvent.entity_id == str(user.id))
        )
        assert "user.invited" in list(events)

    members = owner_client.get("/api/v1/organization/members", headers=_owner_headers()).json()
    invited = next(row for row in members["members"] if row["email"] == INVITEE)
    assert invited["lifecycle_status"] == "invited"
    assert invited["authentication_method"] == "sso"


def test_resend_sends_the_link_again_until_they_sign_in(
    owner_client: TestClient, identity: FakeIdentity
) -> None:
    _connect()
    _, body = _invite(owner_client)
    user_id = UUID(str(body["user_id"]))
    resent = owner_client.post(
        f"/api/v1/organization/members/{user_id}/invitation", headers=_owner_headers()
    )
    assert resent.status_code == 200, resent.text
    assert len(identity.emails) == 2

    with _session() as db:
        user = db.get(User, user_id)
        assert user is not None
        user.last_login_at = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
        user.sso_subject = "kc-1"
        db.commit()
    again = owner_client.post(
        f"/api/v1/organization/members/{user_id}/invitation", headers=_owner_headers()
    )
    assert again.status_code == 409


def test_someone_with_a_sign_in_already_gets_no_email(
    owner_client: TestClient, identity: FakeIdentity
) -> None:
    _connect()
    identity.existing[INVITEE] = IdentityUser(id="kc-old", email=INVITEE, has_password=True)
    status, body = _invite(owner_client)
    assert status == 201
    assert body["outcome"] == "existing_sign_in"
    assert identity.emails == []


def test_invitation_refusals(owner_client: TestClient, identity: FakeIdentity) -> None:
    # No AequorOS identity connection: the organization's people live in its own IdP.
    status, _ = _invite(owner_client)
    assert status == 409
    _connect()
    # Outside the organization's email domains.
    status, _ = _invite(owner_client, "someone@gmail.example")
    assert status == 422
    # The identity service is down: nothing is kept, so trying again works.
    identity.fail = True
    status, _ = _invite(owner_client)
    assert status == 502
    with _session() as db:
        assert db.scalar(select(User).where(User.email == INVITEE)) is None
    identity.fail = False
    status, _ = _invite(owner_client)
    assert status == 201
    # Twice: the second asks for Resend.
    status, body = _invite(owner_client)
    assert status == 409
    assert "Resend" in str(body)


def test_another_identity_provider_cannot_invite(
    owner_client: TestClient, identity: FakeIdentity
) -> None:
    _connect(issuer="https://accounts.google.com")
    status, _ = _invite(owner_client)
    assert status == 409
    assert identity.created == []


def test_only_an_owner_may_invite(db_client: TestClient, identity: FakeIdentity) -> None:
    _connect()
    response = db_client.post(
        "/api/v1/organization/members/invitations",
        headers=headers(roles=("account_admin",)),
        json={"email": INVITEE},
    )
    assert response.status_code == 403, response.text
    assert identity.created == []
