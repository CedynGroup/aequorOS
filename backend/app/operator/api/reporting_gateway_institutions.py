"""Every institution on the AequorOS Reporting Gateway (staff console, channel operator only).

AequorOS client banks are enrolled from their tenant page, where AequorOS holds their
keys. These routes manage the channel itself: list every institution, and stop one at once
by suspending it, revoking a client or retiring a key, which one person may do. Anything
that lets an institution file takes two people (``reporting_gateway_changes``). None of
this touches a tenant, so no inspection session applies; every call, successful or not,
is an operator audit entry.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, HTTPException
from sqlalchemy.orm import Session

from app.operator.api.reporting_gateway import GatewayTransport, gateway_operator
from app.operator.deps import OperatorAdmin, OperatorContext, OperatorDb, record_operator_action
from app.reporting.public import (
    GatewayClientRevoke,
    GatewayInstitution,
    GatewayInstitutionList,
    GatewayInstitutionStatusChange,
    GatewayInstitutionSuspend,
    gateway_institutions,
)

router = APIRouter(prefix="/reporting-gateway/institutions", tags=["operator-reporting-gateway"])

type _Detail = dict[str, str | bool | None]


def _refused(
    db: Session, operator: OperatorContext, action: str, detail: _Detail, exc: HTTPException
) -> None:
    """Record a refused act in its own transaction; the caller re-raises."""
    db.rollback()
    record_operator_action(
        db,
        operator,
        action=f"{action}_failed",
        detail={**detail, "succeeded": False, "status_code": exc.status_code},
    )
    db.commit()


def _audited_read[T](  # noqa: PLR0913 - the read, its audit name and its evidence
    db: Session,
    operator: OperatorContext,
    action: str,
    detail: _Detail,
    read: Callable[[], T],
    evidence: Callable[[T], _Detail] | None = None,
) -> T:
    """Run one gateway read and record it, refused or not, before answering."""
    try:
        result = read()
    except HTTPException as exc:
        _refused(db, operator, action, detail, exc)
        raise
    record_operator_action(
        db,
        operator,
        action=action,
        detail={**detail, **(evidence(result) if evidence else {}), "succeeded": True},
    )
    db.commit()
    return result


@router.get("", response_model=GatewayInstitutionList)
def list_reporting_gateway_institutions(
    db: OperatorDb, operator: OperatorAdmin, transport: GatewayTransport
) -> GatewayInstitutionList:
    """Every institution on the channel, by code, with its AequorOS bank where it has one."""
    return _audited_read(
        db,
        operator,
        "reporting_gateway.institutions_read",
        {},
        lambda: gateway_institutions.list_institutions(db, gateway_operator(), transport),
        lambda result: {"count": str(len(result.items))},
    )


@router.get("/{code}", response_model=GatewayInstitution)
def get_reporting_gateway_institution(
    code: str, db: OperatorDb, operator: OperatorAdmin, transport: GatewayTransport
) -> GatewayInstitution:
    return _audited_read(
        db,
        operator,
        "reporting_gateway.institution_read",
        {"institution_code": code},
        lambda: gateway_institutions.get_institution(db, gateway_operator(), code, transport),
    )


@router.post("/{code}/signing-keys/{kid}/retire", response_model=GatewayInstitution)
def retire_reporting_gateway_signing_key(  # noqa: PLR0913 - path, session, actor, transport
    code: str,
    kid: str,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> GatewayInstitution:
    """Retire a signature key; filings already signed with it stay verifiable."""
    action = "reporting_gateway.signing_key_retired"
    detail: _Detail = {"institution_code": code, "kid": kid}
    try:
        result = gateway_institutions.retire_signing_key(
            db, gateway_operator(), code, kid, transport
        )
    except HTTPException as exc:
        _refused(db, operator, action, detail, exc)
        raise
    record_operator_action(db, operator, action=action, detail={**detail, "succeeded": True})
    db.commit()
    return result


@router.post("/{code}/status", response_model=GatewayInstitution)
def change_reporting_gateway_institution_status(  # noqa: PLR0913 - path, body, session, actor, transport
    code: str,
    payload: GatewayInstitutionSuspend,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> GatewayInstitution:
    """Suspend an institution: its clients then get no tokens. Going live takes two people."""
    action = "reporting_gateway.institution_status_changed"
    detail: _Detail = {"institution_code": code, "status": payload.status, "reason": payload.reason}
    try:
        result = gateway_institutions.change_status(
            db,
            gateway_operator(),
            code,
            GatewayInstitutionStatusChange(status=payload.status, reason=payload.reason),
            transport,
        )
    except HTTPException as exc:
        _refused(db, operator, action, detail, exc)
        raise
    record_operator_action(db, operator, action=action, detail={**detail, "succeeded": True})
    db.commit()
    return result


@router.post("/{code}/clients/{client_id}/revoke", response_model=GatewayInstitution)
def revoke_reporting_gateway_client(  # noqa: PLR0913 - path, body, session, actor, transport
    code: str,
    client_id: str,
    payload: GatewayClientRevoke,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> GatewayInstitution:
    """Revoke one of the institution's API clients."""
    action = "reporting_gateway.client_revoked"
    detail: _Detail = {"institution_code": code, "client_id": client_id, "reason": payload.reason}
    try:
        result = gateway_institutions.revoke_client(
            db, gateway_operator(), code, client_id, payload, transport
        )
    except HTTPException as exc:
        _refused(db, operator, action, detail, exc)
        raise
    record_operator_action(db, operator, action=action, detail={**detail, "succeeded": True})
    db.commit()
    return result
