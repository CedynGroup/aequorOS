"""SSO connection configuration: AequorOS' own OIDC relying-party settings.

One row per organization (``sso_connections``): the bank's IdP issuer, client id,
and a client secret sealed with the same AES-256-GCM credential envelope the
market-data vault uses (``CREDENTIAL_VAULT_MASTER_KEY``). Reads through the API
are write-only for the secret — responses carry only ``client_secret_set``. The
single plaintext read path is :func:`resolve_client_config`, which serves the
dashboard's server-to-server NextAuth config fetch (gated by ``SSO_INTERNAL_KEY``
at the route layer) and the token-verification lookup in
:mod:`app.identity.service.authentication`.

Several organizations may each enable a connection. The dashboard learns which one
a person signs in with from their email domain (:func:`discovery_organization`) or
from an invitation link, and asks for that organization's client config. That
choice only decides where the browser is sent: the tenant is still decided by the
verified token's issuer and audience, so two enabled connections may never share an
issuer and client id, and an email domain may route to one organization only.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from fastapi import HTTPException, status
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.security import is_loopback_issuer_allowed
from app.db.base import utc_now
from app.identity.models.sso_connection import SsoConnection

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.orm import Session

_SECRET_KEY = "client_secret"
_MAX_ROUTING_AUDIENCES = 8


@dataclass(frozen=True)
class SsoClientConfig:
    """Transient decrypted OIDC client config — use for one exchange, then discard."""

    issuer: str
    client_id: str
    client_secret: str
    enabled: bool


def _master_key() -> bytes:
    from app.market_data.public import (  # noqa: PLC0415 - adapter registry imports identity
        derive_master_key,
    )

    key_material = get_settings().market_data.credential_vault_master_key
    if not key_material:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Credential vault is not configured (CREDENTIAL_VAULT_MASTER_KEY unset).",
        )
    return derive_master_key(key_material)


def normalize_domains(domains: list[str]) -> list[str]:
    """Lower-case, strip, dedupe (order-preserving), drop empties.

    A pasted email address ("cfo@bank.com") is a domain-list footgun — it would
    never match anything at sign-in — so anything containing '@' is reduced to
    the part after its last '@'.
    """
    seen: list[str] = []
    for raw in domains:
        domain = raw.strip().lower().rsplit("@", 1)[-1]
        if domain and domain not in seen:
            seen.append(domain)
    return seen


def get_connection(db: Session, organization_id: str) -> SsoConnection | None:
    return db.scalar(select(SsoConnection).where(SsoConnection.organization_id == organization_id))


def upsert_connection(  # noqa: PLR0913 - a connection is configured in one call
    db: Session,
    *,
    organization_id: str,
    issuer: str,
    client_id: str,
    client_secret: str | None,
    allowed_email_domains: list[str],
    enabled: bool,
    jit_enabled: bool = False,
    actor_user_id: UUID | None,
) -> SsoConnection:
    """Create or update the org's SSO connection. ``client_secret=None`` keeps
    the stored secret; a non-empty value replaces it (write-only semantics)."""
    from app.market_data.public import (  # noqa: PLC0415 - adapter registry imports identity
        credential_fingerprint,
        encrypt_credential_envelope,
    )

    issuer = issuer.strip().rstrip("/")
    # The same carve-out the request schema and the verifier honour: a plain-http
    # issuer is a local stub IdP, accepted on loopback and on an undeployed
    # environment only, so the e2e stack can register its issuer through this
    # path rather than around it.
    if not issuer.startswith("https://") and not is_loopback_issuer_allowed(issuer):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Issuer must be an https:// URL exactly as the IdP publishes it.",
        )
    domains = normalize_domains(allowed_email_domains)
    if jit_enabled and not domains:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Automatic account creation requires at least one allowed email "
                "domain — without it, any valid public account could sign up."
            ),
        )
    if enabled:
        _serialize_routing_changes(db)
        _refuse_shared_routing(
            db,
            organization_id=organization_id,
            issuer=issuer,
            client_id=client_id.strip(),
            domains=domains,
        )
    connection = get_connection(db, organization_id)
    if connection is None:
        connection = SsoConnection(organization_id=organization_id)
        db.add(connection)
    connection.issuer = issuer
    connection.client_id = client_id.strip()
    connection.allowed_email_domains = domains
    connection.jit_enabled = jit_enabled
    connection.updated_by = actor_user_id
    if client_secret:
        connection.client_secret_ciphertext = encrypt_credential_envelope(
            _master_key(),
            institution_id=str(organization_id),
            vendor="sso:oidc",
            credentials={_SECRET_KEY: client_secret},
            issued_at=utc_now(),
            expires_at=None,
        )
        connection.client_secret_fingerprint = credential_fingerprint({_SECRET_KEY: client_secret})
    if enabled and not connection.client_secret_ciphertext:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Cannot enable SSO before a client secret is set.",
        )
    connection.enabled = enabled
    db.commit()
    db.refresh(connection)
    return connection


#: One lock for every organization's SSO routing keys (issuer and client id, email
#: domains): the overlap check reads other organizations' rows, so two saves must not
#: both pass it before either commits.
_ROUTING_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"sso-connection-routing").digest()[:8], byteorder="big", signed=True
)


def _serialize_routing_changes(db: Session) -> None:
    """Hold the routing lock until this transaction commits or rolls back.

    The email domains are a JSON list, so no unique index can cover them; serializing
    the check-and-write across organizations closes the race instead. A save waiting on
    the lock re-reads after the first one commits and sees its routing keys.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    _ = db.execute(select(func.pg_advisory_xact_lock(_ROUTING_LOCK_KEY)))


def _refuse_shared_routing(
    db: Session, *, organization_id: str, issuer: str, client_id: str, domains: list[str]
) -> None:
    """Refuse an enabled connection another organization's enabled connection overlaps.

    The same issuer and client id would make the verified token ambiguous, and the
    same email domain would make discovery ambiguous; both fail closed at sign-in, so
    refuse them when they are configured instead. The lookup runs through
    :mod:`app.identity.service.pre_tenant` because the other organizations' rows are
    invisible under this tenant's row-level security.
    """
    from app.identity.service import pre_tenant  # noqa: PLC0415 - pre_tenant imports this module

    others = [
        other
        for other in pre_tenant.sso_organizations(db, issuer=issuer, audience=client_id)
        if other != organization_id
    ]
    if others:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Another organization already signs in with this issuer and client id. "
                "Each organization needs its own client at the identity provider."
            ),
        )
    for domain in domains:
        if any(
            other != organization_id for other in pre_tenant.sso_domain_organizations(db, domain)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Another organization already signs in people from {domain}.",
            )


def _open_secret(connection: SsoConnection) -> str:
    from app.market_data.public import (  # noqa: PLC0415 - adapter registry imports identity
        CredentialVaultError,
        decrypt_credential_envelope,
    )

    if not connection.client_secret_ciphertext:
        return ""
    try:
        envelope = decrypt_credential_envelope(_master_key(), connection.client_secret_ciphertext)
    except CredentialVaultError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Stored SSO client secret cannot be decrypted.",
        ) from exc
    return str(dict(cast(dict[str, object], envelope.get("credentials", {}))).get(_SECRET_KEY, ""))


def find_enabled_by_issuer_audience(
    db: Session, *, issuer: str, audience: object
) -> SsoConnection | None:
    """Route unverified hints only when they identify exactly one connection.

    OIDC permits a list-valued ``aud`` claim.  All string audiences participate
    in routing, but zero or multiple enabled matches fail closed: an ambiguous
    issuer/audience tuple cannot be allowed to choose an organization's identity
    namespace by database row order.
    """
    audiences = routing_audiences(audience)
    if not audiences:
        return None
    connections = db.scalars(
        select(SsoConnection).where(
            SsoConnection.enabled.is_(True),
            SsoConnection.issuer == routing_issuer(issuer),
            SsoConnection.client_id.in_(audiences),
        )
    ).all()
    return connections[0] if len(connections) == 1 else None


def routing_issuer(issuer: str) -> str:
    """The stored form of an issuer hint."""
    return issuer.rstrip("/")


def routing_audiences(audience: object) -> list[str]:
    """The string audiences an unverified ``aud`` claim may route by, or none."""
    raw_audiences = cast(list[object], audience) if isinstance(audience, list) else [audience]
    if len(raw_audiences) > _MAX_ROUTING_AUDIENCES:
        return []
    return sorted({value for value in raw_audiences if isinstance(value, str) and value})


#: Without an organization the dashboard can only start the one enabled connection.
MULTIPLE_ENABLED_CONNECTIONS = HTTPException(
    status_code=status.HTTP_409_CONFLICT,
    detail="Several organizations sign in with SSO; say which organization is signing in.",
)


def resolve_client_config(
    db: Session, organization_id: str | None = None
) -> SsoClientConfig | None:
    """An enabled connection's full client config, secret included.

    With ``organization_id`` the caller has already entered that organization (see
    :func:`app.identity.service.pre_tenant.enter_sso_client_organization`) and gets
    its connection, or ``None`` when it has no enabled one. Without it, exactly one
    enabled connection is served and several are refused: the dashboard cannot know
    which to start, and must discover the organization first.
    """
    if organization_id is not None:
        connection = get_connection(db, organization_id)
        if connection is None or not connection.enabled:
            return None
    else:
        connections = db.scalars(select(SsoConnection).where(SsoConnection.enabled.is_(True))).all()
        if not connections:
            return None
        if len(connections) > 1:
            raise MULTIPLE_ENABLED_CONNECTIONS
        connection = connections[0]
    return SsoClientConfig(
        issuer=connection.issuer,
        client_id=connection.client_id,
        client_secret=_open_secret(connection),
        enabled=True,
    )
