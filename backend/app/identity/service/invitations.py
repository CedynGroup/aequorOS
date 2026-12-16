"""Invite people into an organization that signs in through AequorOS identity.

An account administrator names a person by email. AequorOS creates their account at
once (active, single sign-on, no grants yet) and the identity service emails them a
link to verify their email, choose a password and set up an authenticator. Their
first sign-in through the organization's connection links the identity by email,
the same path every SSO account takes; until then the Members list shows them as
invited. Inviting grants no authority: access comes from grants added in Members,
exactly as for anyone else.

Only an organization whose enabled SSO connection is the AequorOS identity realm can
invite: for a bank's own identity provider (Entra, Okta, Google) the bank manages its
people there, and AequorOS cannot email them a password link.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final
from urllib.parse import urlencode
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import IdentitySettings, get_settings
from app.core.tenancy import TenantContext
from app.identity.models.sso_connection import SsoConnection
from app.identity.models.user import User
from app.identity.service import authentication, membership, sso_config
from app.identity.service.identity_service import (
    IdentityService,
    IdentityServiceError,
    IdentityUser,
)
from app.services import audit

#: The scalar role is compatibility-only; authority comes from grants (as for SSO approval).
INVITED_ROLE: Final = "viewer"


class InvitationOutcome(StrEnum):
    #: A new sign-in was created and the setup email sent.
    EMAIL_SENT = "email_sent"
    #: The person already has an AequorOS sign-in with a password; they can sign in now.
    EXISTING_SIGN_IN = "existing_sign_in"


class InvitationError(Exception):
    """A refusal the administrator can act on. ``status_code`` is the HTTP status."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code: int = status_code
        self.message: str = message


@dataclass(frozen=True)
class InvitationResult:
    user_id: UUID
    email: str
    outcome: InvitationOutcome


IdentityFactory = Callable[[IdentitySettings], IdentityService]


def is_invited(user: User) -> bool:
    """Active, single sign-on, and never signed in: the invitation is still open."""
    return (
        user.is_active
        and user.auth_provider == "oidc"
        and user.sso_subject is None
        and user.last_login_at is None
    )


def _identity_connection(db: Session, organization_id: str) -> SsoConnection:
    settings = get_settings().identity
    connection = sso_config.get_connection(db, organization_id)
    if connection is None or not connection.enabled or connection.issuer != settings.issuer:
        raise InvitationError(
            409,
            "Inviting people needs this organization to sign in through AequorOS identity. "
            "Ask AequorOS to set up its sign-in, then invite again.",
        )
    if not settings.configured:
        raise InvitationError(503, "Inviting people is not set up on this deployment yet.")
    return connection


def _return_url(settings: IdentitySettings, organization_id: str) -> str:
    """Where the email link lands after setup: the bank sign-in, routed to this organization."""
    return f"{settings.bank_app_base_url}/login?{urlencode({'organization': organization_id})}"


def _names(display_name: str | None, email: str) -> tuple[str, str]:
    name = (display_name or "").strip() or email.split("@", 1)[0]
    first, _, last = name.partition(" ")
    return first, last


def _send(
    factory: IdentityFactory | None,
    *,
    connection: SsoConnection,
    email: str,
    display_name: str | None,
) -> InvitationOutcome:
    settings = get_settings().identity
    service = (factory or IdentityService)(settings)
    try:
        existing: IdentityUser | None = service.find_user(email)
        if existing is not None and existing.has_password:
            return InvitationOutcome.EXISTING_SIGN_IN
        if existing is None:
            first, last = _names(display_name, email)
            existing = service.create_user(email, first_name=first, last_name=last)
        service.send_setup_email(
            existing,
            client_id=connection.client_id,
            redirect_uri=_return_url(settings, connection.organization_id),
        )
        return InvitationOutcome.EMAIL_SENT
    finally:
        service.close()


def invite(
    db: Session,
    ctx: TenantContext,
    *,
    email: str,
    display_name: str | None,
    identity: IdentityFactory | None = None,
) -> InvitationResult:
    """Create the account and send the setup email, or refuse with a reason."""
    organization_id = ctx.organization_id
    address = email.strip().lower()
    connection = _identity_connection(db, organization_id)
    domain = address.rpartition("@")[2]
    if connection.allowed_email_domains and domain not in connection.allowed_email_domains:
        raise InvitationError(
            422,
            f"This organization signs in people from {', '.join(connection.allowed_email_domains)} "
            "only. Invite an address at one of those domains.",
        )
    existing = db.scalar(
        select(User).where(
            User.organization_id == organization_id, func.lower(User.email) == address
        )
    )
    if existing is not None:
        if is_invited(existing):
            raise InvitationError(
                409, "This person is already invited. Use Resend invitation instead."
            )
        raise InvitationError(
            409,
            "This email already belongs to a member of this organization. Find them in Members.",
        )
    user = User(
        organization_id=organization_id,
        email=address,
        display_name=(display_name or "").strip() or None,
        role=INVITED_ROLE,
        auth_provider="oidc",
        is_active=True,
    )
    db.add(user)
    db.flush()
    _ = membership.ensure_baseline_membership(
        db, user=user, granted_by_id=f"invitation:{ctx.actor_user_id}", commit=False
    )
    # The identity service is asked before the account is committed: if it refuses,
    # nothing is kept and the administrator can simply try again.
    try:
        outcome = _send(identity, connection=connection, email=address, display_name=display_name)
    except IdentityServiceError as exc:
        db.rollback()
        raise InvitationError(502, f"{exc.message} No account was created.") from exc
    _ = audit.record_event(
        db,
        ctx,
        event_type="user.invited",
        entity_type="user",
        entity_id=user.id,
        details={"email": address, "outcome": outcome.value},
    )
    db.commit()
    db.refresh(user)
    authentication.provision_signer_identity(db, user)
    db.commit()
    return InvitationResult(user_id=user.id, email=address, outcome=outcome)


def resend(
    db: Session,
    ctx: TenantContext,
    *,
    user_id: UUID,
    identity: IdentityFactory | None = None,
) -> InvitationResult:
    """Send the setup email again to someone whose invitation is still open."""
    organization_id = ctx.organization_id
    connection = _identity_connection(db, organization_id)
    user = db.scalar(
        select(User).where(User.organization_id == organization_id, User.id == user_id)
    )
    if user is None:
        raise InvitationError(404, "No such member.")
    if not is_invited(user):
        raise InvitationError(409, "This member has already signed in; there is nothing to resend.")
    try:
        outcome = _send(
            identity, connection=connection, email=user.email, display_name=user.display_name
        )
    except IdentityServiceError as exc:
        raise InvitationError(502, exc.message) from exc
    _ = audit.record_event(
        db,
        ctx,
        event_type="user.invitation_resent",
        entity_type="user",
        entity_id=user.id,
        details={"email": user.email, "outcome": outcome.value},
    )
    db.commit()
    return InvitationResult(user_id=user.id, email=user.email, outcome=outcome)
