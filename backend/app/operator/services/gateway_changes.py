"""Two-person control over the reporting gateway.

A change to who may file through the gateway is asked for by one member of staff and
carried out only when a different one approves it. The approver decides on the stored
request, which is never edited; the gateway is called with that content and nothing else.

Protective acts (suspend, revoke, retire) stay with one person, so that staff can stop
a compromised client at once.

An approval is claimed and committed before the gateway is called, then completed or
released, so two approvers can never carry out the same request and a crash leaves a
claim that lapses rather than a request stuck for good.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.base import utc_now
from app.models import OperatorGatewayChangeRequest
from app.operator.deps import OperatorContext
from app.operator.gateway_schemas import GatewayChangeKind, GatewayChangeRead, GatewayChangeStatus

#: A request nobody decides in this time must be asked for again.
REQUEST_LIFETIME = timedelta(days=7)
#: An approval still being carried out after this long was interrupted.
_CLAIM_LIFETIME = timedelta(minutes=5)

_ERROR_LENGTH = 500


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _conflict(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)


def same_person(left: str, right: str) -> bool:
    return left.strip().casefold() == right.strip().casefold()


def _claim_lapsed(row: OperatorGatewayChangeRequest, now: datetime) -> bool:
    return (
        row.status == "approved"
        and row.completed_at is None
        and row.decided_at is not None
        and _aware(row.decided_at) + _CLAIM_LIFETIME <= now
    )


def _standing(row: OperatorGatewayChangeRequest, now: datetime) -> GatewayChangeStatus:
    if row.status == "approved" and row.completed_at is None:
        return "pending" if _claim_lapsed(row, now) else "carrying_out"
    if row.status == "pending" and _aware(row.expires_at) <= now:
        return "expired"
    return cast(GatewayChangeStatus, row.status)


def _public_key(payload: Mapping[str, object]) -> Mapping[str, object] | None:
    for holder in ("client", "signing_key"):
        inner = payload.get(holder)
        if isinstance(inner, dict):
            jwk = cast(dict[str, object], inner).get("public_jwk")
            if isinstance(jwk, dict):
                return cast(dict[str, object], jwk)
    return None


def key_thumbprint(jwk: Mapping[str, object]) -> str:
    """RFC 7638 thumbprint of an EC public key."""
    members = {name: jwk.get(name) for name in ("crv", "kty", "x", "y")}
    canonical = json.dumps(members, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(canonical.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def read(row: OperatorGatewayChangeRequest, viewer: OperatorContext) -> GatewayChangeRead:
    standing = _standing(row, utc_now())
    payload = cast(dict[str, object], row.payload)
    jwk = _public_key(payload)
    return GatewayChangeRead(
        id=row.id,
        kind=cast(GatewayChangeKind, row.kind),
        status=standing,
        institution_code=row.institution_code,
        organization_id=row.organization_id,
        bank_id=row.bank_id,
        payload=row.payload,
        key_thumbprint=key_thumbprint(jwk) if jwk is not None else None,
        reason=row.reason,
        requested_by=row.requested_by,
        requested_at=row.requested_at,
        expires_at=row.expires_at,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        decision_note=row.decision_note,
        completed_at=row.completed_at,
        result=row.result,
        last_error=row.last_error,
        can_approve=standing == "pending" and not same_person(row.requested_by, viewer.email),
    )


def ask(  # noqa: PLR0913 - one request, one argument per fact it records
    db: Session,
    operator: OperatorContext,
    *,
    kind: GatewayChangeKind,
    institution_code: str,
    payload: Mapping[str, object],
    reason: str,
    organization_id: str | None = None,
    bank_id: str | None = None,
) -> OperatorGatewayChangeRequest:
    """Record a request. One may be open per kind and institution; the caller commits."""
    now = utc_now()
    earlier = db.scalar(
        select(OperatorGatewayChangeRequest)
        .where(
            OperatorGatewayChangeRequest.kind == kind,
            OperatorGatewayChangeRequest.institution_code == institution_code,
            OperatorGatewayChangeRequest.status == "pending",
        )
        .with_for_update()
    )
    waiting = _conflict(
        f"A request like this is already waiting for institution {institution_code}. "
        "Have it approved, declined or withdrawn first."
    )
    if earlier is not None:
        if _standing(earlier, now) != "expired":
            raise waiting
        earlier.status = "withdrawn"
        earlier.decided_at = now
        earlier.decision_note = "Not decided in time."
        db.flush()
    row = OperatorGatewayChangeRequest(
        kind=kind,
        status="pending",
        institution_code=institution_code,
        organization_id=organization_id,
        bank_id=bank_id,
        payload=dict(payload),
        reason=reason.strip(),
        requested_by=operator.email,
        requested_at=now,
        expires_at=now + REQUEST_LIFETIME,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise waiting from exc
    return row


def _locked(
    db: Session, request_id: UUID, *, organization_id: str | None, bank_id: str | None
) -> OperatorGatewayChangeRequest:
    """The request, within the bank it names; a request of another bank is not found."""
    row = db.scalar(
        select(OperatorGatewayChangeRequest)
        .where(
            OperatorGatewayChangeRequest.id == request_id,
            OperatorGatewayChangeRequest.organization_id == organization_id
            if organization_id is not None
            else OperatorGatewayChangeRequest.organization_id.is_(None),
            OperatorGatewayChangeRequest.bank_id == bank_id
            if bank_id is not None
            else OperatorGatewayChangeRequest.bank_id.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found.")
    return row


def _require_open(row: OperatorGatewayChangeRequest, now: datetime) -> None:
    standing = _standing(row, now)
    if standing == "pending":
        return
    raise _conflict(
        {
            "expired": "This request was not decided in time. Ask for the change again.",
            "carrying_out": "Someone is already carrying out this request.",
        }.get(standing, f"This request is already {standing}.")
    )


def approve(  # noqa: PLR0913 - the decision, its scope and the act it releases
    db: Session,
    operator: OperatorContext,
    request_id: UUID,
    *,
    note: str | None,
    carry_out: Callable[[OperatorGatewayChangeRequest], Mapping[str, object] | None],
    organization_id: str | None = None,
    bank_id: str | None = None,
) -> OperatorGatewayChangeRequest:
    """Approve a request and carry it out; commits the claim, the caller commits the rest.

    If the gateway refuses or cannot be reached, the request goes back to pending with
    the reason recorded, and the error is raised for the approver.
    """
    now = utc_now()
    row = _locked(db, request_id, organization_id=organization_id, bank_id=bank_id)
    _require_open(row, now)
    if same_person(row.requested_by, operator.email):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You asked for this change, so someone else must approve it.",
        )
    row.status = "approved"
    row.decided_by = operator.email
    row.decided_at = now
    row.decision_note = note
    row.last_error = None
    db.commit()
    try:
        result = carry_out(row)
    except Exception as exc:
        db.rollback()
        detail = (
            str(cast(object, exc.detail))
            if isinstance(exc, HTTPException)
            else "The change did not complete."
        )
        _release(db, request_id, organization_id, bank_id, claimed_at=now, error=detail)
        raise
    row = _locked(db, request_id, organization_id=organization_id, bank_id=bank_id)
    row.completed_at = utc_now()
    row.result = dict(result) if result is not None else None
    db.flush()
    return row


def _release(  # noqa: PLR0913 - the claim to undo, within its scope
    db: Session,
    request_id: UUID,
    organization_id: str | None,
    bank_id: str | None,
    *,
    claimed_at: datetime,
    error: str,
) -> None:
    row = _locked(db, request_id, organization_id=organization_id, bank_id=bank_id)
    if row.completed_at is None and row.decided_at is not None:
        if _aware(row.decided_at) != claimed_at:
            return  # Someone took over a lapsed claim; it is theirs now.
        row.status = "pending"
        row.decided_by = None
        row.decided_at = None
        row.decision_note = None
        row.last_error = error[:_ERROR_LENGTH]
    db.commit()


def decline(  # noqa: PLR0913 - the decision and its scope
    db: Session,
    operator: OperatorContext,
    request_id: UUID,
    *,
    note: str,
    organization_id: str | None = None,
    bank_id: str | None = None,
) -> OperatorGatewayChangeRequest:
    """Close a request without acting on it: withdrawn by its author, else declined."""
    now = utc_now()
    row = _locked(db, request_id, organization_id=organization_id, bank_id=bank_id)
    _require_open(row, now)
    row.status = "withdrawn" if same_person(row.requested_by, operator.email) else "declined"
    row.decided_by = operator.email
    row.decided_at = now
    row.decision_note = note.strip()
    db.flush()
    return row


def latest_for_bank(
    db: Session, organization_id: str, bank_id: str
) -> OperatorGatewayChangeRequest | None:
    return db.scalar(
        select(OperatorGatewayChangeRequest)
        .where(
            OperatorGatewayChangeRequest.organization_id == organization_id,
            OperatorGatewayChangeRequest.bank_id == bank_id,
        )
        .order_by(OperatorGatewayChangeRequest.requested_at.desc())
        .limit(1)
    )


def recent(
    db: Session, *, institution_code: str | None = None, limit: int = 100
) -> list[OperatorGatewayChangeRequest]:
    """Requests, newest first, across the channel: staff records, not tenant data."""
    query = select(OperatorGatewayChangeRequest)
    if institution_code is not None:
        query = query.where(OperatorGatewayChangeRequest.institution_code == institution_code)
    return list(
        db.scalars(query.order_by(OperatorGatewayChangeRequest.requested_at.desc()).limit(limit))
    )
