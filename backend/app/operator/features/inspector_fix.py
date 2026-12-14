"""Session-gated deep tenant FIXES (Tenant Inspector, the write side).

Each route REMEDIATES a bank issue from inside an ACTIVE inspection session:
it (1) resolves the caller's active session, opened for changes to the bank being
fixed, via ``require_change_session`` (403 ``inspection_required`` with no session,
``change_session_required`` with a read-only one), (2) performs the fix on the operator's
cross-tenant BYPASSRLS session — NEVER a tenant impersonation token — and
(3) writes an ``inspector.fix.*`` row to ``operator_audit_log`` before the single
commit, so the action and its audit land (or roll back) atomically. ``note`` is
required on every action and is carried into the audit detail. All work is
org-scoped; a fix never touches another tenant.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.live.public import live_refresh_triggers
from app.operator.deps import Operator, OperatorDb, record_operator_action
from app.operator.inspection import require_change_session, require_session_bank
from app.operator.schemas import (
    FixConfigChangeRead,
    FixConfigRequest,
    FixJobEnqueuedRead,
    FixOfficialRunRequest,
    FixRecomputeRequest,
    FixRedriveDedupRead,
    FixRedriveDedupRequest,
    FixRerunIngestionRead,
    FixRerunIngestionRequest,
)
from app.operator.services import inspector_fix
from app.services.public_ids import normalize_public_id

router = APIRouter(prefix="/tenants", tags=["operator-inspector-fix"])


@router.post("/{org_id}/fix/recompute", response_model=FixJobEnqueuedRead)
def fix_recompute(
    org_id: str, payload: FixRecomputeRequest, db: OperatorDb, operator: Operator
) -> FixJobEnqueuedRead:
    """Recompute the bank's live metrics (enqueues a ``pipeline_refresh``).
    Session-gated + audited as ``inspector.fix.recompute``."""
    organization_id = normalize_public_id(org_id)
    bank_id = normalize_public_id(payload.bank_id) if payload.bank_id else None
    session = require_change_session(db, operator, organization_id, bank_id)
    result = inspector_fix.recompute(db, organization_id, payload)
    require_session_bank(session, result.bank_id)
    record_operator_action(
        db,
        operator,
        action="inspector.fix.recompute",
        target_org=organization_id,
        detail={
            "session_id": str(session.id),
            "note": payload.note,
            "bank_id": result.bank_id,
            "as_of_date": result.as_of_date,
            "job_id": str(result.read.job_id),
        },
    )
    db.commit()
    return result.read


@router.post("/{org_id}/fix/official-run", response_model=FixJobEnqueuedRead)
def fix_official_run(
    org_id: str, payload: FixOfficialRunRequest, db: OperatorDb, operator: Operator
) -> FixJobEnqueuedRead:
    """Mint an immutable official filing run (enqueues an ``official_run``).
    Session-gated + audited as ``inspector.fix.official_run``."""
    organization_id = normalize_public_id(org_id)
    bank_id = normalize_public_id(payload.bank_id) if payload.bank_id else None
    session = require_change_session(db, operator, organization_id, bank_id)
    result = inspector_fix.official_run(db, organization_id, payload)
    require_session_bank(session, result.bank_id)
    record_operator_action(
        db,
        operator,
        action="inspector.fix.official_run",
        target_org=organization_id,
        detail={
            "session_id": str(session.id),
            "note": payload.note,
            "bank_id": result.bank_id,
            "as_of_date": result.as_of_date,
            "job_id": str(result.read.job_id),
        },
    )
    db.commit()
    return result.read


@router.post("/{org_id}/fix/rerun-ingestion", response_model=FixRerunIngestionRead)
def fix_rerun_ingestion(
    org_id: str, payload: FixRerunIngestionRequest, db: OperatorDb, operator: Operator
) -> FixRerunIngestionRead:
    """Re-process an ingestion batch (404 if the batch is not this org's).
    Session-gated + audited as ``inspector.fix.rerun_ingestion``."""
    organization_id = normalize_public_id(org_id)
    bank_id = inspector_fix.batch_bank(db, organization_id, payload.batch_id)
    session = require_change_session(db, operator, organization_id, bank_id)
    result = inspector_fix.rerun_ingestion(db, organization_id, payload)
    record_operator_action(
        db,
        operator,
        action="inspector.fix.rerun_ingestion",
        target_org=organization_id,
        detail={
            "session_id": str(session.id),
            "note": payload.note,
            "batch_id": str(payload.batch_id),
            "job_id": str(result.job_id),
        },
    )
    db.commit()
    return result


@router.post("/{org_id}/fix/redrive-dedup", response_model=FixRedriveDedupRead)
def fix_redrive_dedup(
    org_id: str, payload: FixRedriveDedupRequest, db: OperatorDb, operator: Operator
) -> FixRedriveDedupRead:
    """Re-drive a stranded ML-ETL dedup pass (re-enqueues ``etl_dedup``).

    The only way back for a batch whose dedup job exhausted its attempts — the
    queue will never retry it and nothing else re-enqueues it. Manual by design
    (see ``inspector_fix.redrive_dedup``). Session-gated + audited as
    ``inspector.fix.redrive_dedup``, carrying the recorded failure it recovers
    from so the audit says what was being fixed."""
    organization_id = normalize_public_id(org_id)
    bank_id = inspector_fix.batch_bank(db, organization_id, payload.batch_id)
    session = require_change_session(db, operator, organization_id, bank_id)
    result = inspector_fix.redrive_dedup(db, organization_id, payload)
    record_operator_action(
        db,
        operator,
        action="inspector.fix.redrive_dedup",
        target_org=organization_id,
        detail={
            "session_id": str(session.id),
            "note": payload.note,
            "batch_id": str(payload.batch_id),
            "job_id": str(result.job_id),
            "previous_dedup_status": result.previous_dedup_status,
            "previous_job_id": (
                str(result.previous_job_id) if result.previous_job_id is not None else None
            ),
            "previous_job_error": result.previous_job_error,
        },
    )
    db.commit()
    return result


@router.post("/{org_id}/fix/config", response_model=FixConfigChangeRead)
def fix_config(
    org_id: str, payload: FixConfigRequest, db: OperatorDb, operator: Operator
) -> FixConfigChangeRead:
    """Apply a scoped, reversible config change — ``mapping_active`` toggle or
    ``threshold_value`` supersession (404 if the target is not this org's).
    Session-gated + audited as ``inspector.fix.config`` with before + after."""
    organization_id = normalize_public_id(org_id)
    session = require_change_session(db, operator, organization_id, None)
    result = inspector_fix.apply_config(db, organization_id, payload, approved_by=operator.email)
    if isinstance(result.after.get("bank_id"), str):
        require_session_bank(session, result.after["bank_id"])
    if result.kind == "threshold_value" and result.after.get("register") == "liquidity":
        bank_id = result.after.get("bank_id")
        if not isinstance(bank_id, str):
            raise RuntimeError("Bank-local liquidity correction requires bank_id.")
        refresh_job = live_refresh_triggers.enqueue_bank_change(
            db,
            organization_id=organization_id,
            bank_id=bank_id,
            reason=f"operator threshold superseded:{result.target_id}",
        )
        refresh_count = int(refresh_job is not None)
    else:
        refresh_count = (
            len(
                live_refresh_triggers.enqueue_organization_change(
                    db,
                    organization_id=organization_id,
                    reason=f"operator threshold superseded:{result.target_id}",
                )
            )
            if result.kind == "threshold_value"
            else 0
        )
    record_operator_action(
        db,
        operator,
        action="inspector.fix.config",
        target_org=organization_id,
        detail={
            "session_id": str(session.id),
            "note": payload.note,
            "kind": result.kind,
            "target_id": result.target_id,
            "before": result.before,
            "after": result.after,
            "live_refreshes_enqueued": refresh_count,
        },
    )
    db.commit()
    return result
