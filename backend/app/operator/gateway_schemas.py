"""Staff-plane schemas for two-person changes to the reporting gateway."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from app.operator.schemas import ClosedModel
from app.reporting.public import (
    GatewayClientIssue,
    GatewayEnrolmentRead,
    GatewayEnrolmentRequest,
    GatewayInstitutionCreate,
    GatewaySigningKeyRegister,
)
from app.schemas.common import JsonObject

type GatewayChangeKind = Literal[
    "bank_enrolment", "institution_enrolment", "client_issue", "signing_key", "go_live"
]
#: ``expired`` is a pending request nobody decided in time; it can no longer be approved.
type GatewayChangeStatus = Literal[
    "pending", "carrying_out", "approved", "declined", "withdrawn", "expired"
]
type Reason = Annotated[str, Field(min_length=3, max_length=500)]
type InstitutionCode = Annotated[str, Field(pattern=r"^\d{4}$")]


class BankEnrolmentAsk(GatewayEnrolmentRequest):
    """Ask for a bank to be enrolled; nothing happens until someone else approves."""

    reason: Reason


class InstitutionEnrolmentAsk(ClosedModel):
    kind: Literal["institution_enrolment"]
    reason: Reason
    institution: GatewayInstitutionCreate


class ClientIssueAsk(ClosedModel):
    kind: Literal["client_issue"]
    reason: Reason
    institution_code: InstitutionCode
    client: GatewayClientIssue


class SigningKeyAsk(ClosedModel):
    kind: Literal["signing_key"]
    reason: Reason
    institution_code: InstitutionCode
    signing_key: GatewaySigningKeyRegister


class GoLiveAsk(ClosedModel):
    """Mark an institution live, or lift its suspension."""

    kind: Literal["go_live"]
    reason: Reason
    institution_code: InstitutionCode


class GatewayChangeAsk(ClosedModel):
    change: Annotated[
        InstitutionEnrolmentAsk | ClientIssueAsk | SigningKeyAsk | GoLiveAsk,
        Field(discriminator="kind"),
    ]


class GatewayChangeDecision(ClosedModel):
    note: str | None = Field(default=None, max_length=500)


class GatewayChangeDecline(ClosedModel):
    note: Reason


class GatewayChangeRead(ClosedModel):
    id: UUID
    kind: GatewayChangeKind
    status: GatewayChangeStatus
    institution_code: str
    organization_id: str | None
    bank_id: str | None
    #: Exactly what will be sent to the gateway: the approver decides on this.
    payload: JsonObject
    #: SHA-256 thumbprint (RFC 7638) of the public key asked for, to confirm with the
    #: institution by another channel before approving.
    key_thumbprint: str | None
    reason: str
    requested_by: str
    requested_at: datetime
    expires_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    decision_note: str | None
    completed_at: datetime | None
    result: JsonObject | None
    last_error: str | None
    #: Whether the person reading this may approve it: never their own request.
    can_approve: bool


class GatewayChangeList(ClosedModel):
    items: list[GatewayChangeRead]


class BankGatewayRead(GatewayEnrolmentRead):
    """A bank's enrolment, with the enrolment request in progress or last decided."""

    enrolment_request: GatewayChangeRead | None = None
