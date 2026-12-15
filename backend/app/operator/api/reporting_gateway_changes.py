"""Two-person changes to the reporting gateway (staff console, channel operator only).

Letting an institution file (enrolling it, issuing it an API client, registering its
signature key, marking it live) is asked for by one administrator and carried out when
another approves. An AequorOS client bank's enrolment appears in the list but is decided
on its tenant page, inside an inspection session for that bank.

No route here touches a tenant, so no inspection session applies. Every request,
decision and failure is an operator audit entry.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query

from app.operator.api.reporting_gateway import GatewayTransport, gateway_operator
from app.operator.deps import OperatorAdmin, OperatorDb, record_operator_action
from app.operator.gateway_schemas import (
    GatewayChangeAsk,
    GatewayChangeDecision,
    GatewayChangeDecline,
    GatewayChangeList,
    GatewayChangeRead,
    InstitutionEnrolmentAsk,
)
from app.operator.models import OperatorGatewayChangeRequest
from app.operator.services import gateway_changes
from app.reporting.public import (
    GatewayClientIssue,
    GatewayInstitutionCreate,
    GatewayInstitutionStatusChange,
    GatewaySigningKeyRegister,
    gateway_institutions,
)

router = APIRouter(prefix="/reporting-gateway/change-requests", tags=["operator-reporting-gateway"])


@router.get("", response_model=GatewayChangeList)
def list_reporting_gateway_changes(
    db: OperatorDb,
    operator: OperatorAdmin,
    institution_code: Annotated[str | None, Query(pattern=r"^\d{4}$")] = None,
) -> GatewayChangeList:
    """Requests and decisions, newest first."""
    rows = gateway_changes.recent(db, institution_code=institution_code)
    record_operator_action(
        db,
        operator,
        action="reporting_gateway.changes_read",
        detail={"institution_code": institution_code, "count": str(len(rows))},
    )
    db.commit()
    return GatewayChangeList(items=[gateway_changes.read(row, operator) for row in rows])


@router.post("", response_model=GatewayChangeRead, status_code=201)
def request_reporting_gateway_change(
    payload: GatewayChangeAsk, db: OperatorDb, operator: OperatorAdmin, transport: GatewayTransport
) -> GatewayChangeRead:
    """Ask for a change. The gateway is only read, never changed, until it is approved."""
    change = payload.change
    if isinstance(change, InstitutionEnrolmentAsk):
        code = change.institution.code
        gateway_institutions.refuse_client_bank_code(db, code)
    else:
        code = change.institution_code
        if change.kind != "go_live":
            gateway_institutions.refuse_aequoros_bank(db, code)
        # Refused now, rather than after someone has been asked to approve it.
        _ = gateway_institutions.get_institution(db, gateway_operator(), code, transport)
    row = gateway_changes.ask(
        db,
        operator,
        kind=change.kind,
        institution_code=code,
        payload=change.model_dump(mode="json", exclude={"kind", "reason"}),
        reason=change.reason,
    )
    record_operator_action(
        db,
        operator,
        action=f"reporting_gateway.{change.kind}_requested",
        detail={"institution_code": code, "request_id": str(row.id), "reason": change.reason},
    )
    db.commit()
    return gateway_changes.read(row, operator)


@router.post("/{request_id}/approve", response_model=GatewayChangeRead)
def approve_reporting_gateway_change(
    request_id: UUID,
    payload: GatewayChangeDecision,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> GatewayChangeRead:
    """Approve someone else's request and carry it out on the gateway."""

    def carry_out(request: OperatorGatewayChangeRequest) -> Mapping[str, object] | None:
        identity, code = gateway_operator(), request.institution_code
        content = cast(dict[str, object], request.payload)
        if request.kind == "institution_enrolment":
            _ = gateway_institutions.enrol_institution(
                db,
                identity,
                GatewayInstitutionCreate.model_validate(content["institution"]),
                transport,
            )
            return None
        if request.kind == "client_issue":
            # The id and certificate are handed to the institution; both are public.
            return gateway_institutions.issue_client(
                db, identity, code, GatewayClientIssue.model_validate(content["client"]), transport
            ).model_dump(mode="json")
        if request.kind == "signing_key":
            _ = gateway_institutions.register_signing_key(
                db,
                identity,
                code,
                GatewaySigningKeyRegister.model_validate(content["signing_key"]),
                transport,
            )
            return None
        _ = gateway_institutions.change_status(
            db,
            identity,
            code,
            GatewayInstitutionStatusChange(status="live", reason=request.reason),
            transport,
        )
        return None

    try:
        row = gateway_changes.approve(
            db, operator, request_id, note=payload.note, carry_out=carry_out
        )
    except HTTPException as exc:
        db.rollback()
        record_operator_action(
            db,
            operator,
            action="reporting_gateway.change_failed",
            detail={
                "request_id": str(request_id),
                "succeeded": False,
                "status_code": exc.status_code,
            },
        )
        db.commit()
        raise
    result = cast(dict[str, object], row.result or {})
    record_operator_action(
        db,
        operator,
        action=f"reporting_gateway.{row.kind}_approved",
        detail={
            "institution_code": row.institution_code,
            "request_id": str(row.id),
            "requested_by": row.requested_by,
            "client_id": result.get("client_id"),
            "reason": row.reason,
        },
    )
    db.commit()
    return gateway_changes.read(row, operator)


@router.post("/{request_id}/decline", response_model=GatewayChangeRead)
def decline_reporting_gateway_change(
    request_id: UUID, payload: GatewayChangeDecline, db: OperatorDb, operator: OperatorAdmin
) -> GatewayChangeRead:
    """Decline a request, or withdraw your own. The gateway is not called."""
    row = gateway_changes.decline(db, operator, request_id, note=payload.note)
    record_operator_action(
        db,
        operator,
        action=f"reporting_gateway.{row.kind}_{row.status}",
        detail={
            "institution_code": row.institution_code,
            "request_id": str(row.id),
            "reason": payload.note,
        },
    )
    db.commit()
    return gateway_changes.read(row, operator)
