"""Enrol a bank on the AequorOS Reporting Gateway (staff console, channel operator only).

The gateway is AequorOS' own reporting channel; enrolment is setup the channel
operator performs, so banks never handle certificates or keys. It takes two people:
one member of staff asks for the enrolment, another approves it, and only then is the
gateway called. It writes into one tenant's configuration, so every write needs an
inspection session opened for changes to that bank. Every read, request, decision and
failure is an operator audit entry; an enrolment is also recorded in the bank's own
audit trail.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.config import get_operator_settings
from app.operator.deps import (
    OperatorAdmin,
    OperatorContext,
    OperatorDb,
    record_operator_action,
)
from app.operator.gateway_schemas import (
    BankEnrolmentAsk,
    BankGatewayRead,
    GatewayChangeDecision,
    GatewayChangeDecline,
)
from app.operator.inspection import require_active_inspection, require_change_session
from app.operator.models import OperatorGatewayChangeRequest
from app.operator.services import gateway_changes
from app.reporting.public import (
    GatewayCertificateRenewalRequest,
    GatewayEnrolmentRequest,
    GatewayIdentity,
    gateway_enrolment,
    gateway_renewal,
)
from app.services.public_ids import normalize_public_id


def get_reporting_gateway_transport() -> httpx.BaseTransport | None:
    """The network transport for gateway calls. Tests override this dependency
    with a fake gateway; the route itself never chooses a transport."""
    return None


GatewayTransport = Annotated[httpx.BaseTransport | None, Depends(get_reporting_gateway_transport)]

router = APIRouter(
    prefix="/tenants/{org_id}/banks/{bank_id}/reporting-gateway",
    tags=["operator-reporting-gateway"],
)


def gateway_operator() -> GatewayIdentity:
    """The staff plane's gateway credential, or a 503 saying it is not configured."""
    settings = get_operator_settings()
    return gateway_enrolment.operator_identity(
        base_url=settings.reporting_gateway_url,
        directory=settings.reporting_gateway_operator_dir,
        forward_certificate=settings.reporting_gateway_forward_client_certificate,
    )


def _current(  # noqa: PLR0913 - one bank, its reader and what just happened
    db: Session,
    operator: OperatorContext,
    org_id: str,
    bank_id: str,
    transport: httpx.BaseTransport | None,
    message: str | None = None,
) -> BankGatewayRead:
    """What the console shows: the record, checked against the gateway as it is now."""
    settings = get_operator_settings()
    try:
        identity: GatewayIdentity | HTTPException = gateway_operator()
    except HTTPException as exc:
        identity = exc
    live = gateway_enrolment.live_enrolment(
        db,
        org_id,
        bank_id,
        operator=identity,
        schedule=gateway_enrolment.RenewalSchedule(
            enabled=settings.reporting_gateway_renewal_enabled,
            interval_seconds=float(settings.reporting_gateway_renewal_check_seconds),
            renew_before_days=settings.reporting_gateway_renew_before_days,
        ),
        message=message,
        transport=transport,
    )
    request = gateway_changes.latest_for_bank(db, org_id, bank_id)
    asked = gateway_changes.read(request, operator) if request is not None else None
    return BankGatewayRead.model_validate({**live.model_dump(), "enrolment_request": asked})


@router.get("", response_model=BankGatewayRead)
def get_reporting_gateway_enrolment(
    org_id: str, bank_id: str, db: OperatorDb, operator: OperatorAdmin, transport: GatewayTransport
) -> BankGatewayRead:
    """The bank's enrolment, checked against the gateway. Never returns key material."""
    org_id, bank_id = normalize_public_id(org_id), normalize_public_id(bank_id)
    inspection = require_active_inspection(db, operator, org_id)
    result = _current(db, operator, org_id, bank_id, transport)
    record_operator_action(
        db,
        operator,
        action="reporting_gateway.read",
        target_org=org_id,
        detail={
            "bank_id": bank_id,
            "enrolled": result.enrolled,
            "state": result.state,
            "session_id": str(inspection.id),
        },
    )
    db.commit()
    return result


@router.post("/enrolment-requests", response_model=BankGatewayRead, status_code=201)
def request_reporting_gateway_enrolment(  # noqa: PLR0913 - path, body, session, actor, transport
    org_id: str,
    bank_id: str,
    payload: BankEnrolmentAsk,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> BankGatewayRead:
    """Ask for the bank to be enrolled, or enrolled again. Nothing is sent to the gateway."""
    org_id, bank_id = normalize_public_id(org_id), normalize_public_id(bank_id)
    inspection = require_change_session(db, operator, org_id, bank_id)
    code = gateway_enrolment.resolve_institution_code(db, org_id, bank_id, payload.institution_code)
    request = gateway_changes.ask(
        db,
        operator,
        kind="bank_enrolment",
        institution_code=code,
        payload={
            "institution_code": code,
            "environment": get_operator_settings().reporting_gateway_environment,
            "contacts": [contact.model_dump() for contact in payload.contacts],
        },
        reason=payload.reason,
        organization_id=org_id,
        bank_id=bank_id,
    )
    record_operator_action(
        db,
        operator,
        action="reporting_gateway.enrolment_requested",
        target_org=org_id,
        detail={
            "bank_id": bank_id,
            "request_id": str(request.id),
            "institution_code": code,
            "reason": payload.reason,
            "session_id": str(inspection.id),
        },
    )
    db.commit()
    return _current(
        db, operator, org_id, bank_id, transport, "Request sent. Another administrator approves it."
    )


@router.post("/enrolment-requests/{request_id}/approve", response_model=BankGatewayRead)
def approve_reporting_gateway_enrolment(  # noqa: PLR0913 - path, body, session, actor, transport
    org_id: str,
    bank_id: str,
    request_id: UUID,
    payload: GatewayChangeDecision,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> BankGatewayRead:
    """Approve someone else's request and enrol the bank on the gateway.

    Creates the bank's API client key and filing signature key in the platform
    vault, has the gateway issue the client and register the key, then tests
    the bank's connection. Nothing is filed and nothing is signed. If the gateway
    does not complete it, the request stays open and can be approved again.
    """
    org_id, bank_id = normalize_public_id(org_id), normalize_public_id(bank_id)
    inspection = require_change_session(db, operator, org_id, bank_id)
    session_id = str(inspection.id)
    message: list[str | None] = []

    def carry_out(request: OperatorGatewayChangeRequest) -> Mapping[str, object]:
        content: dict[str, object] = dict(request.payload)
        environment = get_operator_settings().reporting_gateway_environment
        if content.pop("environment", None) != environment:
            raise HTTPException(
                status_code=409,
                detail=(
                    "The gateway environment has changed since this was requested. "
                    "Decline it and ask again."
                ),
            )
        enrolled = gateway_enrolment.enrol_bank(
            db,
            org_id,
            bank_id,
            GatewayEnrolmentRequest.model_validate(content),
            operator=gateway_operator(),
            environment=environment,
            transport=transport,
        )
        message.append(enrolled.message)
        return {
            "client_id": enrolled.client_id,
            "signing_kid": enrolled.signing_kid,
            "connection_test_ok": enrolled.last_connection_test_ok,
        }

    detail: dict[str, object] = {
        "bank_id": bank_id,
        "request_id": str(request_id),
        "session_id": session_id,
    }
    try:
        request = gateway_changes.approve(
            db,
            operator,
            request_id,
            note=payload.note,
            carry_out=carry_out,
            organization_id=org_id,
            bank_id=bank_id,
        )
    except HTTPException as exc:
        db.rollback()
        record_operator_action(
            db,
            operator,
            action="reporting_gateway.enrolment_failed",
            target_org=org_id,
            detail={**detail, "succeeded": False, "status_code": exc.status_code},
        )
        db.commit()
        raise
    record_operator_action(
        db,
        operator,
        action="reporting_gateway.enrolled",
        target_org=org_id,
        detail={
            **detail,
            **(request.result or {}),
            "institution_code": request.institution_code,
            "requested_by": request.requested_by,
            "reason": request.reason,
        },
    )
    db.commit()
    return _current(db, operator, org_id, bank_id, transport, message[0] if message else None)


@router.post("/enrolment-requests/{request_id}/decline", response_model=BankGatewayRead)
def decline_reporting_gateway_enrolment(  # noqa: PLR0913 - path, body, session, actor, transport
    org_id: str,
    bank_id: str,
    request_id: UUID,
    payload: GatewayChangeDecline,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> BankGatewayRead:
    """Decline a request, or withdraw your own. The gateway is not called."""
    org_id, bank_id = normalize_public_id(org_id), normalize_public_id(bank_id)
    inspection = require_change_session(db, operator, org_id, bank_id)
    request = gateway_changes.decline(
        db, operator, request_id, note=payload.note, organization_id=org_id, bank_id=bank_id
    )
    record_operator_action(
        db,
        operator,
        action=f"reporting_gateway.enrolment_{request.status}",
        target_org=org_id,
        detail={
            "bank_id": bank_id,
            "request_id": str(request.id),
            "reason": payload.note,
            "session_id": str(inspection.id),
        },
    )
    db.commit()
    return _current(db, operator, org_id, bank_id, transport)


@router.post("/connection-test", response_model=BankGatewayRead)
def test_reporting_gateway_connection(
    org_id: str, bank_id: str, db: OperatorDb, operator: OperatorAdmin, transport: GatewayTransport
) -> BankGatewayRead:
    """Test the connection as the bank: a token and the gateway's keys, nothing filed."""
    org_id, bank_id = normalize_public_id(org_id), normalize_public_id(bank_id)
    inspection = require_change_session(db, operator, org_id, bank_id)
    passed, message = gateway_enrolment.check_bank_connection(
        db, org_id, bank_id, transport=transport
    )
    record_operator_action(
        db,
        operator,
        action="reporting_gateway.connection_tested",
        target_org=org_id,
        detail={"bank_id": bank_id, "passed": passed, "session_id": str(inspection.id)},
    )
    db.commit()
    return _current(db, operator, org_id, bank_id, transport, message)


@router.post("/certificate-renewal", response_model=BankGatewayRead)
def renew_reporting_gateway_certificate(  # noqa: PLR0913 - path, body, session, actor, transport
    org_id: str,
    bank_id: str,
    payload: GatewayCertificateRenewalRequest,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> BankGatewayRead:
    """Renew the bank's gateway client certificate now, or resume an unfinished renewal.

    A new key and client are issued and tested as the bank before the bank is switched
    over; the old client is then revoked. The bank keeps its working certificate if
    any step before the switch fails. Nothing is filed and nothing is signed.
    """
    org_id, bank_id = normalize_public_id(org_id), normalize_public_id(bank_id)
    inspection = require_change_session(db, operator, org_id, bank_id)
    session_id = str(inspection.id)
    settings = get_operator_settings()
    identity = gateway_operator()
    try:
        result = gateway_renewal.renew_certificate(
            db,
            org_id,
            bank_id,
            gateway_renewal.RenewalRequest(
                trigger="staff", requested_by=operator.email, reason=payload.reason
            ),
            operator=identity,
            renew_before_days=settings.reporting_gateway_renew_before_days,
            transport=transport,
        )
    except HTTPException as exc:
        db.rollback()
        record_operator_action(
            db,
            operator,
            action="reporting_gateway.certificate_renewal_failed",
            target_org=org_id,
            detail={
                "bank_id": bank_id,
                "succeeded": False,
                "status_code": exc.status_code,
                "reason": payload.reason,
                "session_id": session_id,
            },
        )
        db.commit()
        raise
    renewal = result.certificate_renewal
    record_operator_action(
        db,
        operator,
        action="reporting_gateway.certificate_renewed",
        target_org=org_id,
        detail={
            "bank_id": bank_id,
            "client_id": result.client_id,
            "previous_client_id": renewal.previous_client_id if renewal else None,
            "renewal_status": renewal.status if renewal else None,
            "reason": payload.reason,
            "session_id": session_id,
        },
    )
    db.commit()
    return _current(db, operator, org_id, bank_id, transport, result.message)


@router.post("/certificate-renewal/cancel", response_model=BankGatewayRead)
def cancel_reporting_gateway_certificate_renewal(  # noqa: PLR0913 - path, body, session, actor, transport
    org_id: str,
    bank_id: str,
    payload: GatewayCertificateRenewalRequest,
    db: OperatorDb,
    operator: OperatorAdmin,
    transport: GatewayTransport,
) -> BankGatewayRead:
    """Abandon an unfinished renewal that has not switched the bank over yet.

    A client the gateway already issued for it is revoked and its key discarded; the
    bank keeps its current certificate.
    """
    org_id, bank_id = normalize_public_id(org_id), normalize_public_id(bank_id)
    inspection = require_change_session(db, operator, org_id, bank_id)
    session_id = str(inspection.id)
    settings = get_operator_settings()
    identity = gateway_operator()
    try:
        result = gateway_renewal.cancel_renewal(
            db,
            org_id,
            bank_id,
            gateway_renewal.RenewalRequest(
                trigger="staff", requested_by=operator.email, reason=payload.reason
            ),
            operator=identity,
            renew_before_days=settings.reporting_gateway_renew_before_days,
            transport=transport,
        )
    except HTTPException as exc:
        db.rollback()
        record_operator_action(
            db,
            operator,
            action="reporting_gateway.certificate_renewal_cancel_failed",
            target_org=org_id,
            detail={
                "bank_id": bank_id,
                "succeeded": False,
                "status_code": exc.status_code,
                "reason": payload.reason,
                "session_id": session_id,
            },
        )
        db.commit()
        raise
    record_operator_action(
        db,
        operator,
        action="reporting_gateway.certificate_renewal_cancelled",
        target_org=org_id,
        detail={"bank_id": bank_id, "reason": payload.reason, "session_id": session_id},
    )
    db.commit()
    return _current(db, operator, org_id, bank_id, transport, result.message)
