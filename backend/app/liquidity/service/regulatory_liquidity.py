"""Regulatory liquidity runs: LCR/NSFR engine orchestration, dashboard, BSD-3 preview.

Follows the immutable calculation-run lifecycle: runs commit ``queued`` and
``running`` before executing, persist the full canonical input snapshot with a
SHA-256 ``input_hash``, and record failures as data (named error codes) rather
than HTTP 500s. The arithmetic itself lives in the pure engine at
``app.liquidity.domain.engine``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import TenantContext
from app.core.authorization import Module, Permission, Sensitivity
from app.core.errors import ModuleDataUnavailable
from app.core.logging import get_request_id, reset_request_id, set_request_id
from app.core.observability import Condition, emit
from app.data_engine.public import CanonicalPosition, CanonicalPositionSnapshot
from app.data_engine.service import withdrawal_impact
from app.domain.authority.results import Computed, FigureResult, Refused
from app.identity import public as scoped_authorization
from app.identity.public import Bank, BankRead, BankReportingPeriodRead, get_bank_or_404
from app.liquidity.domain.engine import (
    FACT_GROUP_SECURITIES,
    HQLA_LEVEL_1,
    HQLA_LEVELS,
    SHOCK_FX_DEPRECIATION,
    SHOCK_NMD_RUNOFF_PREFIX,
    CurrencyGapResult,
    LcrResult,
    LiquidityFact,
    LiquidityParams,
    NsfrResult,
    StressedLadder,
    UnsupportedShockError,
    apply_liquidity_stress,
    compute_currency_gaps,
    compute_lcr_result,
    compute_liquidity,
    compute_stressed_ladder,
)
from app.liquidity.domain.ladder import LADDER_HORIZON_DAYS as _LADDER_HORIZON_DAYS
from app.liquidity.domain.ladder import ladder_bucket_index as _ladder_bucket_index
from app.liquidity.schemas.regulatory_liquidity import (
    Bsd3HeaderRead,
    Bsd3NsfrSectionRead,
    Bsd3PreviewRead,
    Bsd3RowRead,
    Bsd3SummaryRowRead,
    Bsd3WeightedRowRead,
    LiquidityDashboardLineRead,
    LiquidityDashboardRead,
    LiquidityMetricsRead,
    LiquidityScenarioBatchCreate,
    LiquidityTrendPointRead,
    LiquidityValidationRead,
    RegulatoryLineItemRead,
    RegulatoryMetricResultRead,
    RegulatoryRunBatchRead,
    RegulatoryRunCreate,
    RegulatoryRunErrorRead,
    RegulatoryRunListRead,
    RegulatoryRunRead,
    RegulatoryRunSummaryRead,
    RegulatoryValidationRead,
    RunEvidenceRead,
)
from app.live.domain.reporting import period_windows
from app.live.public import (
    BankFinancialFact,
    BankReportingPeriod,
    FinancialFactRow,
    LiveModuleResult,
    RegulatoryLineItem,
    RegulatoryMetricResult,
    RegulatoryRun,
    RegulatoryValidation,
    current_fact_period_or_409,
    current_snapshot,
    findings_from_validations,
    live_block,
    load_current_facts,
    regulatory_dashboard_batching,
    worst_status,
)
from app.policy.public import (
    ParamCapitalThreshold,
    ParamLcrRunoffRate,
    ParamLiquidityThreshold,
    ParamNsfrWeight,
    ParamStressShock,
    PrefetchedActiveParams,
    base_currency,
    get_active_bank_params,
    get_active_params,
    prefetch_active_params,
    regulator_name,
    regulatory_parameters,
)
from app.policy.public import institution_class as _resolve_institution_class
from app.reporting.service import filing_reconciliation
from app.schemas.common import FigureRefusalRead, JsonObject
from app.services.audit import record_event
from app.stress.service import enterprise_run_visibility

#: Bumped 2026-08-22 (forensic re-audit D-5) from ``v1.0.0``. MAJOR under the
#: rule stated on ``regulatory_capital.ENGINE_VERSION``: the Basel HQLA control
#: (P0-8) added per-level haircuts and the 40% Level-2 / 15% Level-2B caps, and
#: fact derivation now establishes the level instead of stamping ``L1`` on
#: everything (D-6), so a book carrying a non-Level-1 or unclassifiable holding
#: reports a different LCR from the same canonical data. A Level-1-only book is
#: arithmetically unchanged — but the version names the ENGINE GENERATION, not
#: the subset of books whose number happened to move, and a reader cannot tell
#: which subset a sealed run belonged to without it. Historical rows are NOT
#: rewritten.
ENGINE_VERSION = "regulatory-liquidity-v2.0.0"
# v3 (2026-08-07): the snapshot gains the per-currency contractual ladders
# block (Phase 2 item 2 — FRM 16-17 currency gaps / USD funding stress).
INPUT_SCHEMA_VERSION = "bank-facts-v3"
OUTPUT_SCHEMA_VERSION = "liquidity-metrics-v1"
MODULE_LIQUIDITY = "liquidity"
MODULE_IRR = "irr"
MODULE_IRR_SF = "irr_sf"
MODULE_FX = "fx"
MODULE_FTP = "ftp"
MODULE_FORECAST = "forecast"
MODULE_OPTIMIZER = "optimizer"
MODULE_WHATIF = "whatif"
MODULE_REVERSE_STRESS = "reverse_stress"


_FORECASTING_SUMMARY_FIELDS = {
    MODULE_FORECAST: frozenset(
        {
            "avg_roe_pct",
            "year5_car_pct",
            "year5_lcr_pct",
            "year5_nsfr_pct",
            "cumulative_net_income",
            "min_car_pct",
            "min_lcr_pct",
            "min_nsfr_pct",
        }
    ),
    MODULE_OPTIMIZER: frozenset({"candidates_evaluated", "feasible_count"}),
    MODULE_WHATIF: frozenset({"shock_code"}),
    MODULE_REVERSE_STRESS: frozenset(),
}


def _forecasting_summary_metrics(run: RegulatoryRun) -> dict[str, Any]:
    return {
        key: value
        for key, value in run.metrics.items()
        if key in _FORECASTING_SUMMARY_FIELDS[run.module]
        and isinstance(value, (str, int, float, bool, type(None)))
    }


@dataclass(frozen=True)
class _RegulatoryRunAuthorizationPolicy:
    module: Module
    surface_prefix: str
    summary_metrics: Callable[[RegulatoryRun], dict[str, Any]] | None = None


def run_authorization_module(module: str) -> Module | None:
    """The source module whose VIEW authority covers one stored run module.

    :data:`_REGULATORY_RUN_AUTHORIZATION` is the ONE canonical run-module map,
    so any surface that embeds a run (the examiner evidence bundle does) asks
    here instead of restating the mapping. An unknown or future run module
    returns ``None``; every caller must then default-deny it rather than guess
    which module it belongs to.
    """

    policy = _REGULATORY_RUN_AUTHORIZATION.get(module)
    return policy.module if policy is not None else None


def run_authorization_modules() -> dict[str, Module]:
    """Every stored run module with the source module that governs it."""

    return {name: policy.module for name, policy in _REGULATORY_RUN_AUTHORIZATION.items()}


_REGULATORY_RUN_AUTHORIZATION = {
    "capital": _RegulatoryRunAuthorizationPolicy(Module.CAPITAL, "capital"),
    "credit": _RegulatoryRunAuthorizationPolicy(Module.CREDIT, "credit"),
    "enterprise_stress": _RegulatoryRunAuthorizationPolicy(Module.RISK, "enterprise_stress"),
    MODULE_LIQUIDITY: _RegulatoryRunAuthorizationPolicy(
        Module.LIQUIDITY,
        "liquidity",
    ),
    MODULE_FX: _RegulatoryRunAuthorizationPolicy(Module.FX, "fx"),
    MODULE_IRR: _RegulatoryRunAuthorizationPolicy(
        Module.IRRBB,
        "irrbb",
    ),
    # The Standardised Framework answers to the same module authority as the
    # rest of IRRBB, so a binding that hides IRRBB hides it too — listing it
    # here is what makes the generic run list and run detail routes filter it.
    MODULE_IRR_SF: _RegulatoryRunAuthorizationPolicy(
        Module.IRRBB,
        "irrbb_sf",
    ),
    MODULE_FTP: _RegulatoryRunAuthorizationPolicy(Module.FTP, "ftp"),
    # The projection, the optimizer, the what-if lab and the reverse-stress
    # frontier are four run modules under ONE Forecasting authority; a binding
    # that hides Forecasting hides all four from the generic run routes.
    MODULE_FORECAST: _RegulatoryRunAuthorizationPolicy(
        Module.FORECASTING, "forecasting", _forecasting_summary_metrics
    ),
    MODULE_OPTIMIZER: _RegulatoryRunAuthorizationPolicy(
        Module.FORECASTING, "forecasting", _forecasting_summary_metrics
    ),
    MODULE_WHATIF: _RegulatoryRunAuthorizationPolicy(
        Module.FORECASTING, "forecasting", _forecasting_summary_metrics
    ),
    MODULE_REVERSE_STRESS: _RegulatoryRunAuthorizationPolicy(
        Module.FORECASTING, "forecasting", _forecasting_summary_metrics
    ),
}

BASELINE_SCENARIO = "baseline"
LIQUIDITY_SCENARIO_CODES = (
    "baseline",
    "idiosyncratic",
    "market_wide",
    "combined",
    # Cedi-depreciation-coupled FX funding stress (Phase 2 item 2): FX
    # run-off uplifts on the fact engine + fx_depreciation_pct on the
    # per-currency gap layer.
    "usd_funding_stress",
)

# LCR/NSFR is not one of the Guide's BSD forms (official BSD3 = Large
# Exposures); the preview is labelled by its honest return code.
BSD3_FORM_CODE = "LCR-NSFR"
BSD3_FORM_TITLE = "Liquidity Returns (LCR & NSFR)"


def preview_note(regulator: str) -> str:
    """Shared BSD preview disclaimer, jurisdiction-resolved by the caller."""
    return f"PREVIEW ONLY — This system does not file submissions with {regulator}."


_ZERO = Decimal("0")
# Only these fact groups participate in LCR/NSFR; keeping the snapshot scoped to
# them makes the input hash insensitive to unrelated (capital/market) fact edits.
_LIQUIDITY_FACT_GROUPS = (
    "balance_sheet",
    "lcr_inflow",
    "loan_exposure",
    "off_balance",
    "securities",
)


class LiquidityRunError(Exception):
    """Domain input failure persisted onto the run instead of raising HTTP 500."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True)
class _ActiveLiquidityParams:
    outflow_rates: dict[str, Decimal]
    inflow_rates: dict[str, Decimal]
    asf_weights: dict[str, Decimal]
    rsf_weights: dict[str, Decimal]
    thresholds: dict[str, Decimal]
    #: Basel HQLA haircuts + Level-2 caps from the regulatory-parameter control
    #: plane (enterprise audit P0-8). Partial by design — see
    #: ``regulatory_parameters.HqlaParameters``.
    hqla: regulatory_parameters.HqlaParameters


@dataclass(frozen=True)
class _LiquidityDashboardBatch:
    runs: dict[UUID, RegulatoryRun]
    facts: dict[UUID, list[BankFinancialFact]]
    runoff: PrefetchedActiveParams[ParamLcrRunoffRate]
    nsfr: PrefetchedActiveParams[ParamNsfrWeight]
    thresholds: PrefetchedActiveParams[ParamCapitalThreshold]
    governed: regulatory_parameters.PrefetchedParameterResolver


def create_liquidity_run(
    db: Session, ctx: TenantContext, bank_id: str, payload: RegulatoryRunCreate
) -> RegulatoryRunRead:
    _require_actor(ctx)
    bank = get_bank_or_404(db, ctx, bank_id)
    period = _get_period_or_404(db, ctx, bank, payload.reporting_period_id)
    # Audit 2026-08-22 D-3(b): this endpoint mints the same immutable runs as an
    # activation but never went through ``derive_facts``, so the balance-sheet
    # control had no say over LCR or NSFR reached this way.
    filing_reconciliation.assert_filing_reconciled(
        db, ctx, bank, as_of=period.period_end, period_id=period.id, purpose="official_run"
    )
    return _create_and_execute(db, ctx, bank, period, payload.scenario_code)


def run_all_liquidity_scenarios(
    db: Session, ctx: TenantContext, bank_id: str, payload: LiquidityScenarioBatchCreate
) -> RegulatoryRunBatchRead:
    _require_actor(ctx)
    bank = get_bank_or_404(db, ctx, bank_id)
    period = _get_period_or_404(db, ctx, bank, payload.reporting_period_id)
    # See ``create_liquidity_run``: the 22-scenario batch is the same mint.
    filing_reconciliation.assert_filing_reconciled(
        db, ctx, bank, as_of=period.period_end, period_id=period.id, purpose="official_run"
    )
    runs = [
        _create_and_execute(db, ctx, bank, period, scenario_code)
        for scenario_code in LIQUIDITY_SCENARIO_CODES
    ]
    return RegulatoryRunBatchRead(bank_id=bank.id, reporting_period_id=period.id, runs=runs)


def list_regulatory_runs(  # noqa: PLR0913
    db: Session,
    ctx: TenantContext,
    bank_id: str,
    *,
    module: str | None = None,
    reporting_period_id: UUID | None = None,
    scenario_code: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> RegulatoryRunListRead:
    bank = get_bank_or_404(db, ctx, bank_id)
    conditions = (
        RegulatoryRun.organization_id == ctx.organization_id,
        RegulatoryRun.bank_id == bank.id,
    )
    protected_modules = (
        _REGULATORY_RUN_AUTHORIZATION.items()
        if module is None
        else (
            ((module, _REGULATORY_RUN_AUTHORIZATION[module]),)
            if module in _REGULATORY_RUN_AUTHORIZATION
            else ()
        )
    )
    # Several run modules share one authority (the four Forecasting modules),
    # so each distinct policy is decided once and applied to every module it covers.
    allowed_by_policy: dict[_RegulatoryRunAuthorizationPolicy, bool] = {}
    for protected_module, policy in protected_modules:
        if policy not in allowed_by_policy:
            decision = scoped_authorization.evaluate_bank_permission(
                db,
                ctx,
                bank,
                permission=Permission.VIEW,
                module=policy.module,
                sensitivity=Sensitivity.AGGREGATED,
                surface=f"regulatory_run_list_{policy.surface_prefix}",
            )
            allowed_by_policy[policy] = decision is not None and decision.allowed
        if not allowed_by_policy[policy]:
            conditions += (RegulatoryRun.module != protected_module,)
    if module is not None:
        conditions += (RegulatoryRun.module == module,)
    if reporting_period_id is not None:
        conditions += (RegulatoryRun.reporting_period_id == reporting_period_id,)
    if scenario_code is not None:
        conditions += (RegulatoryRun.scenario_code == scenario_code,)
    total = db.scalar(select(func.count()).select_from(RegulatoryRun).where(*conditions)) or 0
    rows = list(
        db.execute(
            select(RegulatoryRun, BankReportingPeriod.label)
            .join(
                BankReportingPeriod,
                RegulatoryRun.reporting_period_id == BankReportingPeriod.id,
            )
            .where(
                *conditions,
                BankReportingPeriod.organization_id == ctx.organization_id,
                BankReportingPeriod.bank_id == bank.id,
            )
            .order_by(RegulatoryRun.created_at.desc(), RegulatoryRun.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    confidential_by_policy: dict[_RegulatoryRunAuthorizationPolicy, bool] = {}
    for run, _label in rows:
        policy = _REGULATORY_RUN_AUTHORIZATION.get(run.module)
        if policy is None or policy.summary_metrics is None or policy in confidential_by_policy:
            continue
        decision = scoped_authorization.evaluate_bank_permission(
            db,
            ctx,
            bank,
            permission=Permission.VIEW,
            module=policy.module,
            sensitivity=Sensitivity.CONFIDENTIAL,
            surface=f"regulatory_run_list_detail_{policy.surface_prefix}",
        )
        confidential_by_policy[policy] = decision is not None and decision.allowed
    return RegulatoryRunListRead(
        bank_id=bank.id,
        runs=[
            enterprise_run_visibility.project_response(
                db,
                ctx,
                bank,
                _read_summary(db, run, label),
                sensitivity=Sensitivity.AGGREGATED,
            )
            if run.module == "enterprise_stress"
            else _read_summary(
                db,
                run,
                label,
                confidential=(
                    confidential_by_policy.get(_REGULATORY_RUN_AUTHORIZATION[run.module], False)
                    if run.module in _REGULATORY_RUN_AUTHORIZATION
                    else False
                ),
            )
            for run, label in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(rows) < total,
    )


def require_regulatory_run_read(db: Session, ctx: TenantContext, bank: Bank, module: str) -> None:
    """Run figures and comparisons share whole-institution module authority."""
    policy = _REGULATORY_RUN_AUTHORIZATION.get(module)
    if policy is not None:
        scoped_authorization.require_resolved_bank_permission(
            db,
            ctx,
            bank,
            permission=Permission.VIEW,
            module=policy.module,
            sensitivity=Sensitivity.CONFIDENTIAL,
            surface=f"regulatory_run_detail_{policy.surface_prefix}",
            denial_status=status.HTTP_404_NOT_FOUND,
            denial_detail="Regulatory run not found.",
        )


def get_regulatory_run(
    db: Session, ctx: TenantContext, bank_id: str, run_id: UUID
) -> RegulatoryRunRead:
    bank = get_bank_or_404(db, ctx, bank_id)
    run = _run_or_404(db, ctx, bank.id, run_id)
    require_regulatory_run_read(db, ctx, bank, run.module)
    response = _read_run(db, ctx, bank, run)
    if run.module == "enterprise_stress":
        return enterprise_run_visibility.project_response(
            db,
            ctx,
            bank,
            response,
            sensitivity=Sensitivity.CONFIDENTIAL,
        )
    return response


def _read_regulatory_run_execution_result(
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    run_id: UUID,
) -> RegulatoryRunRead:
    """Read the run just executed by a module service without re-authorizing."""

    return _read_run(db, ctx, bank, _run_or_404(db, ctx, bank.id, run_id))


#: The stable public name the sibling engines reach through ``app.liquidity.public``.
#: An alias, not a copy: the engine-completion read stays exactly this function.
read_regulatory_run_execution_result = _read_regulatory_run_execution_result


def get_liquidity_dashboard(
    db: Session,
    ctx: TenantContext,
    bank_id: str,
    reporting_period_id: UUID | None = None,
    *,
    resolved_bank: Bank | None = None,
) -> LiquidityDashboardRead:
    bank = resolved_bank or get_bank_or_404(db, ctx, bank_id)
    periods = _list_periods_ascending(db, ctx, bank)
    if reporting_period_id is None:
        period = current_fact_period_or_409(db, ctx, bank, MODULE_LIQUIDITY)
    else:
        period = _get_period_or_404(db, ctx, bank, reporting_period_id)

    batch = _prefetch_dashboard_batch(db, ctx, bank, periods, extra_period=period)
    latest_run = batch.runs.get(period.id) if reporting_period_id is not None else None
    sections: dict[str, list[LiquidityDashboardLineRead]]
    if latest_run is not None:
        metrics = _metrics_from_run(db, latest_run)
        sections = _stored_lines_by_section(db, latest_run)
        validations = [
            LiquidityValidationRead(
                rule_code=item.rule_code,
                passed=item.passed,
                severity=item.severity,  # type: ignore[arg-type]
                message=item.message,
            )
            for item in _stored_validations(db, latest_run)
        ]
        stored = True
    else:
        # Current mode computes from the LIVE plane, exactly as ``compute_live``
        # does. The batch holds ``BankFinancialFact`` — the official spine, which
        # only an official run writes — so a tenant whose live plane is ready but
        # has no official run for its latest date used to fail here with
        # ``financial_facts_missing`` (BI Phase 0 item 2). The trend stays on the
        # batch: a point is a period's official picture or nothing.
        current_facts = (
            load_current_facts(db, ctx, bank, _LIQUIDITY_FACT_GROUPS).facts
            if reporting_period_id is None
            else None
        )
        lcr, nsfr, params = _compute_inline_or_409(
            db, ctx, bank, period, batch=batch, facts=current_facts
        )
        metrics = _metrics_from_results(lcr, nsfr)
        sections = {}
        for item in (
            item
            for result in (lcr, nsfr)
            if isinstance(result, Computed)
            for item in result.value.line_items
        ):
            sections.setdefault(item.section, []).append(
                LiquidityDashboardLineRead(
                    line_code=item.line_code,
                    description=item.description,
                    exposure_amount=item.exposure_amount,
                    rate_pct=item.rate_pct,
                    weighted_amount=item.weighted_amount,
                )
            )
        validations = [
            LiquidityValidationRead(
                rule_code=rule_code,
                passed=passed,
                severity=severity,  # type: ignore[arg-type]
                message=message,
            )
            for rule_code, passed, severity, message in _validation_rows(
                lcr, nsfr, params, base_currency(bank)
            )
        ]
        stored = False

    trend = _build_trend(db, ctx, bank, periods, batch=batch)
    return LiquidityDashboardRead(
        bank=BankRead.model_validate(bank, from_attributes=True),
        period=BankReportingPeriodRead.model_validate(period, from_attributes=True),
        stored=stored,
        latest_run_id=latest_run.id if latest_run is not None else None,
        metrics=metrics,
        hqla_composition=sections.get("hqla", []),
        outflows=sections.get("outflow", []),
        inflows=sections.get("inflow", []),
        asf=sections.get("asf", []),
        rsf=sections.get("rsf", []),
        trend=trend,
        validations=validations,
        live=live_block(db, ctx, bank.id, MODULE_LIQUIDITY),
    )


def get_bsd3_preview(
    db: Session, ctx: TenantContext, bank_id: str, reporting_period_id: UUID
) -> Bsd3PreviewRead:
    bank = scoped_authorization.require_bank_permission(
        db,
        ctx,
        bank_id,
        permission=Permission.VIEW,
        module=Module.REGULATORY,
        sensitivity=Sensitivity.RESTRICTED,
        surface="bsd3_preview",
    )
    period = _get_period_or_404(db, ctx, bank, reporting_period_id)
    run = _latest_succeeded_baseline_run(db, ctx, bank, period.id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "no_baseline_run",
                "message": (
                    "A successful baseline liquidity run is required before the BSD-3 "
                    "preview can be generated for this reporting period."
                ),
            },
        )

    items = list(
        db.scalars(
            select(RegulatoryLineItem)
            .where(
                RegulatoryLineItem.run_id == run.id,
                RegulatoryLineItem.organization_id == run.organization_id,
                RegulatoryLineItem.bank_id == run.bank_id,
            )
            .order_by(RegulatoryLineItem.position)
        )
    )
    by_section: dict[str, list[RegulatoryLineItem]] = {}
    for item in items:
        by_section.setdefault(item.section, []).append(item)

    metrics = _scalar_metrics(run)
    hqla_rows = [
        Bsd3RowRead(
            row_code=f"1.{index}",
            description=item.description,
            amount=item.weighted_amount,
        )
        for index, item in enumerate(by_section.get("hqla", []), start=1)
    ]
    outflow_rows = _weighted_rows(by_section.get("outflow", []), prefix="4")
    inflow_rows = _weighted_rows(by_section.get("inflow", []), prefix="6")
    outflows_total = sum((item.weighted_amount for item in by_section.get("outflow", [])), _ZERO)
    net_outflows = metrics["net_outflows_30d_ghs"]
    capped_inflows = outflows_total - net_outflows
    summary_rows = [
        Bsd3SummaryRowRead(
            row_code="3.0",
            description="Total High Quality Liquid Assets",
            value=metrics["hqla_total_ghs"],
            unit="ghs",
        ),
        Bsd3SummaryRowRead(
            row_code="5.0",
            description="Total Cash Outflows (30 days)",
            value=outflows_total,
            unit="ghs",
        ),
        Bsd3SummaryRowRead(
            row_code="7.0",
            description="Total Cash Inflows After Cap (30 days)",
            value=capped_inflows,
            unit="ghs",
        ),
        Bsd3SummaryRowRead(
            row_code="8.0",
            description="Net Cash Outflows (30 days)",
            value=net_outflows,
            unit="ghs",
        ),
        Bsd3SummaryRowRead(
            row_code="9.0",
            description="Liquidity Coverage Ratio",
            value=metrics["lcr_pct"],
            unit="pct",
        ),
    ]
    nsfr_section = Bsd3NsfrSectionRead(
        asf_rows=_weighted_rows(by_section.get("asf", []), prefix="10"),
        asf_total=Bsd3SummaryRowRead(
            row_code="11.0",
            description="Total Available Stable Funding",
            value=metrics["asf_total_ghs"],
            unit="ghs",
        ),
        rsf_rows=_weighted_rows(by_section.get("rsf", []), prefix="12"),
        rsf_total=Bsd3SummaryRowRead(
            row_code="13.0",
            description="Total Required Stable Funding",
            value=metrics["rsf_total_ghs"],
            unit="ghs",
        ),
        nsfr_ratio=Bsd3SummaryRowRead(
            row_code="14.0",
            description="Net Stable Funding Ratio",
            value=metrics["nsfr_pct"],
            unit="pct",
        ),
    )
    validations = [
        LiquidityValidationRead(
            rule_code=item.rule_code,
            passed=item.passed,
            severity=item.severity,  # type: ignore[arg-type]
            message=item.message,
        )
        for item in _stored_validations(db, run)
    ]
    regulator = regulator_name(db, bank)
    return Bsd3PreviewRead(
        header=Bsd3HeaderRead(
            form_code=BSD3_FORM_CODE,
            form_title=BSD3_FORM_TITLE,
            regulator=regulator,
            bank_name=bank.name,
            license_type=bank.license_type,
            reporting_period_label=period.label,
            period_end=period.period_end,
            currency=bank.currency,
            generated_at=datetime.now(UTC),
            preview_note=preview_note(regulator),
        ),
        run_id=run.id,
        scenario_code=run.scenario_code,  # type: ignore[arg-type]
        hqla_rows=hqla_rows,
        outflow_rows=outflow_rows,
        inflow_rows=inflow_rows,
        summary_rows=summary_rows,
        nsfr=nsfr_section,
        validations=validations,
    )


@dataclass(frozen=True)
class LiquidityScenarioAnalysis:
    """One scenario's computed liquidity picture — engine outputs only."""

    lcr: FigureResult[LcrResult]
    nsfr: FigureResult[NsfrResult]
    params: LiquidityParams[Decimal | None]
    currency_gaps: CurrencyGapResult
    mismatch_limit: Decimal | None
    stressed_ladder: tuple[StressedLadder, ...]


def _execute_scenario_compute(  # noqa: PLR0913 - the official path hands over its loaded inputs
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    period: BankReportingPeriod,
    facts: Sequence[FinancialFactRow],
    active: _ActiveLiquidityParams,
    currency_ladders: dict[str, dict[str, list[str] | str]],
    shocks: dict[str, Decimal],
    scenario_code: str,
) -> LiquidityScenarioAnalysis:
    """The scenario arithmetic shared by official runs and the workbench.

    Extracted from ``_create_and_execute`` so desk analysis and immutable
    regulatory runs are guaranteed to produce identical numbers for identical
    inputs. Pure with respect to run state: raises the module's domain errors,
    never writes a ``RegulatoryRun``.
    """
    engine_facts = tuple(_to_engine_fact(fact) for fact in facts)
    engine_params = _engine_params(active)
    if shocks:
        engine_facts, engine_params = apply_liquidity_stress(
            scenario_code, engine_facts, engine_params, shocks
        )
    if not engine_facts:
        raise LiquidityRunError(
            "financial_facts_missing",
            "The reporting period has no financial facts to analyze.",
            {"reporting_period_id": str(period.id)},
        )
    lcr, nsfr = compute_liquidity_results(engine_facts, engine_params, bank.organization_id)
    ladder_inputs = {
        currency: {
            "assets": _ladder_lists(ladder, "assets"),
            "liabilities": _ladder_lists(ladder, "liabilities"),
        }
        for currency, ladder in currency_ladders.items()
    }
    currency_gaps = compute_currency_gaps(
        ladder_inputs,
        base_currency(bank),
        shocks.get(SHOCK_FX_DEPRECIATION, Decimal(0)),
    )
    mismatch_limit = _currency_mismatch_limit(db, ctx, bank, period.period_end)
    runoff_schedule = {
        int(key.removeprefix(SHOCK_NMD_RUNOFF_PREFIX).removeprefix("h")): value
        for key, value in shocks.items()
        if key.startswith(SHOCK_NMD_RUNOFF_PREFIX)
    }
    stressed_ladder: tuple[StressedLadder, ...] = ()
    if runoff_schedule:
        stressed_ladder = compute_stressed_ladder(
            ladder_inputs,
            {
                currency: Decimal(str(ladder.get("demand_liabilities", "0")))
                for currency, ladder in currency_ladders.items()
            },
            runoff_schedule,
        )
    return LiquidityScenarioAnalysis(
        lcr=lcr,
        nsfr=nsfr,
        params=engine_params,
        currency_gaps=currency_gaps,
        mismatch_limit=mismatch_limit,
        stressed_ladder=stressed_ladder,
    )


def compute_scenario_analysis(  # noqa: PLR0913 - the workbench seam names its full scope
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    period: BankReportingPeriod,
    shocks: dict[str, Decimal],
    scenario_code: str = "analysis",
) -> LiquidityScenarioAnalysis:
    """Workbench seam: compute one scenario without persisting anything."""
    facts = _load_facts(db, ctx, bank, period)
    active = _load_active_params(db, ctx, bank, period.period_end)
    currency_ladders = _currency_ladders(db, ctx, bank, period.period_end)
    return _execute_scenario_compute(
        db, ctx, bank, period, facts, active, currency_ladders, shocks, scenario_code
    )


def _create_and_execute(
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    period: BankReportingPeriod,
    scenario_code: str,
) -> RegulatoryRunRead:
    facts = _load_facts(db, ctx, bank, period)
    active = _load_active_params(db, ctx, bank, period.period_end)
    shocks = (
        _load_shocks(db, ctx, bank, scenario_code, period.period_end)
        if scenario_code != BASELINE_SCENARIO
        else {}
    )
    currency_ladders = _currency_ladders(db, ctx, bank, period.period_end)
    snapshot = _build_snapshot(bank, period, scenario_code, facts, active, shocks, currency_ladders)

    run = RegulatoryRun(
        organization_id=ctx.organization_id,
        bank_id=bank.id,
        reporting_period_id=period.id,
        module=MODULE_LIQUIDITY,
        scenario_code=scenario_code,
        status="queued",
        engine_version=ENGINE_VERSION,
        input_schema_version=INPUT_SCHEMA_VERSION,
        output_schema_version=OUTPUT_SCHEMA_VERSION,
        input_hash=_snapshot_hash(snapshot),
        inputs=snapshot,
        metrics={},
        # Audit D-18: WHICH governed control-plane rows produced the values in
        # ``inputs["parameters"]``. Beside the snapshot, never inside it — row
        # ids and timestamps are identity, not values, and the ``input_hash`` is
        # value-based by contract.
        parameter_provenance=regulatory_parameters.consume_parameter_provenance(db),
        created_by=ctx.actor_user_id,
    )
    db.add(run)
    db.flush()
    record_event(
        db,
        ctx,
        event_type="regulatory_run.started",
        entity_type="regulatory_run",
        entity_id=run.id,
        details={
            "bank_id": str(bank.id),
            "reporting_period_id": str(period.id),
            "module": MODULE_LIQUIDITY,
            "scenario_code": scenario_code,
            "input_hash": run.input_hash,
            "engine_version": ENGINE_VERSION,
        },
    )
    db.commit()

    run.status = "running"
    run.started_at = datetime.now(UTC)
    db.commit()

    run_id = run.id
    try:
        if scenario_code != BASELINE_SCENARIO and not shocks:
            raise LiquidityRunError(
                "missing_parameter",
                f"No liquidity stress shocks are configured for scenario '{scenario_code}'.",
                {"scenario_code": scenario_code},
            )
        analysis = _execute_scenario_compute(
            db,
            ctx,
            bank,
            period,
            sorted(facts, key=lambda fact: json.dumps(_snapshot_fact(fact), sort_keys=True)),
            active,
            currency_ladders,
            shocks,
            scenario_code,
        )
        _persist_success(
            db,
            ctx,
            run,
            _require_figure(analysis.lcr),
            _require_figure(analysis.nsfr),
            analysis.params,
            base_currency(bank),
            analysis.currency_gaps,
            analysis.mismatch_limit,
            analysis.stressed_ladder,
        )
    except LiquidityRunError as exc:
        _persist_failure(db, ctx, run_id, exc)
    except UnsupportedShockError as exc:
        _persist_failure(
            db,
            ctx,
            run_id,
            LiquidityRunError(
                "unsupported_shock",
                str(exc),
                {"scenario_code": exc.scenario_code, "shock_key": exc.shock_key},
            ),
        )
    except HTTPException:
        raise
    except Exception:
        _persist_failure(
            db,
            ctx,
            run_id,
            LiquidityRunError(
                "calculation_error",
                "The liquidity metrics could not be calculated.",
                {
                    "corrective_action": (
                        "Review the run inputs and retry. Contact support if it fails again."
                    )
                },
            ),
        )
    db.expire_all()
    return _read_run(db, ctx, bank, _run_or_404(db, ctx, bank.id, run_id))


def _persist_success(  # noqa: PLR0913, PLR0915
    db: Session,
    ctx: TenantContext,
    run: RegulatoryRun,
    lcr: LcrResult,
    nsfr: NsfrResult,
    params: LiquidityParams[Decimal | None],
    currency: str,
    currency_gaps: CurrencyGapResult,
    mismatch_limit: Decimal | None,
    stressed_ladder: tuple[StressedLadder, ...] = (),
) -> None:
    run.metrics = {
        "lcr_pct": str(lcr.lcr_pct),
        "nsfr_pct": str(nsfr.nsfr_pct),
        "hqla_total_ghs": str(lcr.hqla_total),
        "net_outflows_30d_ghs": str(lcr.net_outflows_total),
        "asf_total_ghs": str(nsfr.asf_total),
        "rsf_total_ghs": str(nsfr.rsf_total),
        "fx_funding_gap_ghs": str(currency_gaps.fx_funding_gap),
        "fx_share_of_liabilities_pct": str(currency_gaps.fx_share_of_liabilities_pct),
        "stressed_fx_funding_gap_ghs": str(currency_gaps.stressed_fx_funding_gap),
        "fx_depreciation_pct": str(currency_gaps.fx_depreciation_pct),
        "currency_gaps": [
            {
                "currency": gap.currency,
                "assets": [str(v) for v in gap.assets],
                "liabilities": [str(v) for v in gap.liabilities],
                "net": [str(v) for v in gap.net],
                "cumulative": [str(v) for v in gap.cumulative],
                "assets_total": str(gap.assets_total),
                "liabilities_total": str(gap.liabilities_total),
                "net_total": str(gap.net_total),
                "stressed_liabilities_total": str(gap.stressed_liabilities_total),
                "stressed_net_total": str(gap.stressed_net_total),
            }
            for gap in currency_gaps.gaps
        ],
    }
    if stressed_ladder:
        # LRMD para 50-54: the behaviourally-modified stress ladder.
        run.metrics["stressed_ladder"] = [
            {
                "currency": entry.currency,
                "contractual_liabilities": [str(v) for v in entry.contractual_liabilities],
                "stressed_liabilities": [str(v) for v in entry.stressed_liabilities],
                "stressed_net": [str(v) for v in entry.stressed_net],
                "stressed_cumulative": [str(v) for v in entry.stressed_cumulative],
                "demand_deposits": str(entry.demand_deposits),
                "stable_core": str(entry.stable_core),
            }
            for entry in stressed_ladder
        ]
    metric_rows: tuple[tuple[str, Decimal, str, Decimal | None, str], ...] = (
        ("lcr_pct", lcr.lcr_pct, "pct", params.lcr_min_pct, lcr.status),
        ("nsfr_pct", nsfr.nsfr_pct, "pct", params.nsfr_min_pct, nsfr.status),
        ("hqla_total_ghs", lcr.hqla_total, "ghs", None, "na"),
        ("net_outflows_30d_ghs", lcr.net_outflows_total, "ghs", None, "na"),
        ("asf_total_ghs", nsfr.asf_total, "ghs", None, "na"),
        ("rsf_total_ghs", nsfr.rsf_total, "ghs", None, "na"),
    )
    for position, (code, value, unit, threshold_min, metric_status) in enumerate(
        metric_rows, start=1
    ):
        db.add(
            RegulatoryMetricResult(
                organization_id=run.organization_id,
                bank_id=run.bank_id,
                run_id=run.id,
                metric_code=code,
                metric_value=value,
                unit=unit,
                threshold_min=threshold_min,
                status=metric_status,
                position=position,
            )
        )
    for position, item in enumerate((*lcr.line_items, *nsfr.line_items), start=1):
        db.add(
            RegulatoryLineItem(
                organization_id=run.organization_id,
                bank_id=run.bank_id,
                run_id=run.id,
                section=item.section,
                line_code=item.line_code,
                description=item.description,
                exposure_amount=item.exposure_amount,
                rate_pct=item.rate_pct,
                weighted_amount=item.weighted_amount,
                position=position,
            )
        )
    for position, (rule_code, passed, severity, message) in enumerate(
        (
            *_validation_rows(Computed(lcr), Computed(nsfr), params, currency),
            *_currency_gap_validations(currency_gaps, mismatch_limit),
        ),
        start=1,
    ):
        db.add(
            RegulatoryValidation(
                organization_id=run.organization_id,
                bank_id=run.bank_id,
                run_id=run.id,
                rule_code=rule_code,
                passed=passed,
                severity=severity,
                message=message,
                position=position,
            )
        )
    run.status = "succeeded"
    run.completed_at = datetime.now(UTC)
    record_event(
        db,
        ctx,
        event_type="regulatory_run.succeeded",
        entity_type="regulatory_run",
        entity_id=run.id,
        details={
            "input_hash": run.input_hash,
            "scenario_code": run.scenario_code,
            "lcr_pct": str(lcr.lcr_pct),
            "nsfr_pct": str(nsfr.nsfr_pct),
        },
    )
    db.commit()


def _persist_failure(
    db: Session, ctx: TenantContext, run_id: UUID, error: LiquidityRunError
) -> None:
    db.rollback()
    run = db.scalar(
        select(RegulatoryRun).where(
            RegulatoryRun.id == run_id,
            RegulatoryRun.organization_id == ctx.organization_id,
        )
    )
    if run is None:  # pragma: no cover - the queued row was committed earlier
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Regulatory run not found."
        )
    run.status = "failed"
    run.completed_at = datetime.now(UTC)
    run.error_code = error.code
    run.error_message = error.message
    run.error_details = error.details
    record_event(
        db,
        ctx,
        event_type="regulatory_run.failed",
        entity_type="regulatory_run",
        entity_id=run.id,
        details={
            "input_hash": run.input_hash,
            "scenario_code": run.scenario_code,
            "error_code": error.code,
        },
    )
    db.commit()


def _validation_rows(
    lcr_result: FigureResult[LcrResult],
    nsfr_result: FigureResult[NsfrResult],
    params: LiquidityParams[Decimal | None],
    currency: str,
) -> tuple[tuple[str, bool, str, str], ...]:
    rows: list[tuple[str, bool, str, str]] = []
    if isinstance(lcr_result, Computed):
        lcr = lcr_result.value
        assert params.lcr_min_pct is not None
        assert params.lcr_amber_floor_pct is not None
        assert params.inflow_cap_pct is not None
        lcr_min = _pct_text(params.lcr_min_pct)
        amber_floor = _pct_text(params.lcr_amber_floor_pct)
        lcr_pct = _pct_text(lcr.lcr_pct)
        lcr_above = lcr.lcr_pct >= params.lcr_min_pct
        lcr_amber = params.lcr_amber_floor_pct <= lcr.lcr_pct < params.lcr_min_pct
        if lcr.inflow_cap_applied:
            cap_message = (
                f"The {_pct_text(params.inflow_cap_pct)}% inflow cap bound: gross inflows of "
                f"{lcr.gross_inflows_total} {currency} were capped at "
                f"{lcr.capped_inflows_total} {currency}."
            )
        else:
            cap_message = (
                f"The {_pct_text(params.inflow_cap_pct)}% inflow cap did not bind: gross inflows "
                f"of {lcr.gross_inflows_total} {currency} are below the cap of "
                f"{lcr.inflow_cap_amount} {currency}."
            )
        composition = lcr.hqla_composition
        if lcr.all_hqla_level1:
            hqla_message = (
                f"All high quality liquid assets are Level 1: {composition.level1} {currency}, "
                "no haircut and no Level-2 cap applicable."
            )
        else:
            bound: list[str] = []
            if composition.level2_cap_applied:
                bound.append(
                    f"the {_pct_text(params.hqla_level2_cap_pct or _ZERO)}% Level-2 cap deducted "
                    f"{composition.level2_cap_adjustment} {currency}"
                )
            if composition.level2b_cap_applied:
                bound.append(
                    f"the {_pct_text(params.hqla_level2b_cap_pct or _ZERO)}% Level-2B cap deducted "
                    f"{composition.level2b_cap_adjustment} {currency}"
                )
            hqla_message = (
                f"HQLA after haircuts: Level 1 {composition.level1}, Level 2A "
                f"{composition.level2a}, Level 2B {composition.level2b} {currency}. "
                + ("; ".join(bound) + "." if bound else "Neither Level-2 cap bound.")
            )

        rows.extend(
            (
                (
                    "lcr_above_minimum",
                    lcr_above,
                    "error",
                    f"LCR of {lcr_pct}% is "
                    + ("at or above" if lcr_above else "below")
                    + f" the {lcr_min}% governed monitoring threshold (Basel reference ratio).",
                ),
                (
                    "lcr_amber_zone",
                    not lcr_amber,
                    "warning",
                    f"LCR of {lcr_pct}% is "
                    + ("inside" if lcr_amber else "outside")
                    + f" the amber zone between {amber_floor}% and {lcr_min}%.",
                ),
                ("inflow_cap_applied", True, "info", cap_message),
                ("hqla_all_level1", lcr.all_hqla_level1, "info", hqla_message),
            )
        )
    if isinstance(nsfr_result, Computed):
        nsfr = nsfr_result.value
        assert params.nsfr_min_pct is not None
        nsfr_min = _pct_text(params.nsfr_min_pct)
        nsfr_pct = _pct_text(nsfr.nsfr_pct)
        nsfr_above = nsfr.nsfr_pct >= params.nsfr_min_pct
        rows.insert(
            2,
            (
                "nsfr_above_minimum",
                nsfr_above,
                "error",
                f"NSFR of {nsfr_pct}% is "
                + ("at or above" if nsfr_above else "below")
                + f" the {nsfr_min}% governed monitoring threshold (Basel reference ratio).",
            ),
        )
    for figure_id, result in (("lcr_pct", lcr_result), ("nsfr_pct", nsfr_result)):
        if isinstance(result, Refused):
            rows.append(
                (
                    f"{figure_id}_refused",
                    False,
                    "error",
                    result.detail.reason if result.detail else result.reason_code,
                )
            )
    return tuple(rows)


def _currency_gap_validations(
    currency_gaps: CurrencyGapResult, mismatch_limit: Decimal | None
) -> list[tuple[str, bool, str, str]]:
    """Board per-currency mismatch limit checks (LMTD para 11(d)).

    Applies only when the Board has adopted ``currency_mismatch_limit_pct``
    in the threshold register: the worst negative cumulative gap of each
    currency, as a percentage of that currency's liabilities, must not
    exceed the limit. Without a Board row no check is invented.
    """
    if mismatch_limit is None:
        return []
    rows: list[tuple[str, bool, str, str]] = []
    for gap in currency_gaps.gaps:
        if gap.liabilities_total <= 0:
            continue
        worst = min(gap.cumulative)
        if worst >= 0:
            rows.append(
                (
                    f"currency_mismatch_{gap.currency.lower()}",
                    True,
                    "info",
                    f"{gap.currency}: no negative cumulative gap.",
                )
            )
            continue
        breach_pct = (-worst) / gap.liabilities_total * Decimal("100")
        passed = breach_pct <= mismatch_limit
        rows.append(
            (
                f"currency_mismatch_{gap.currency.lower()}",
                passed,
                "info" if passed else "warning",
                (
                    f"{gap.currency}: worst cumulative gap {worst} is "
                    f"{breach_pct.quantize(Decimal('0.0001'))}% of currency "
                    f"liabilities against the Board limit of {mismatch_limit}%."
                ),
            )
        )
    return rows


def _scalar_metrics(run: RegulatoryRun) -> dict[str, Decimal]:
    """run.metrics scalars as Decimals, skipping structured blocks
    (``currency_gaps`` is a list of per-currency dicts as of v3)."""
    return {
        key: Decimal(str(value))
        for key, value in run.metrics.items()
        if not isinstance(value, (list, dict))
    }


def _metrics_from_results(
    lcr: FigureResult[LcrResult],
    nsfr: FigureResult[NsfrResult],
    currency_gaps: CurrencyGapResult | None = None,
) -> LiquidityMetricsRead:
    refusals = {
        figure_id: refusal_payload(result)
        for figure_id, result in (("lcr_pct", lcr), ("nsfr_pct", nsfr))
        if isinstance(result, Refused)
    }
    lcr_value = lcr.value if isinstance(lcr, Computed) else None
    nsfr_value = nsfr.value if isinstance(nsfr, Computed) else None
    return LiquidityMetricsRead(
        lcr_pct=lcr_value.lcr_pct if lcr_value else None,
        lcr_status=lcr_value.status if lcr_value else "na",
        nsfr_pct=nsfr_value.nsfr_pct if nsfr_value else None,
        nsfr_status=nsfr_value.status if nsfr_value else "na",
        hqla_total_ghs=lcr_value.hqla_total if lcr_value else None,
        net_outflows_30d_ghs=lcr_value.net_outflows_total if lcr_value else None,
        asf_total_ghs=nsfr_value.asf_total if nsfr_value else None,
        rsf_total_ghs=nsfr_value.rsf_total if nsfr_value else None,
        refusals=refusals,
        fx_funding_gap_ghs=currency_gaps.fx_funding_gap if currency_gaps else None,
        fx_share_of_liabilities_pct=(
            currency_gaps.fx_share_of_liabilities_pct if currency_gaps else None
        ),
        stressed_fx_funding_gap_ghs=(
            currency_gaps.stressed_fx_funding_gap if currency_gaps else None
        ),
    )


def _metrics_from_run(db: Session, run: RegulatoryRun) -> LiquidityMetricsRead:
    statuses = {
        row.metric_code: row.status
        for row in db.scalars(
            select(RegulatoryMetricResult).where(
                RegulatoryMetricResult.run_id == run.id,
                RegulatoryMetricResult.organization_id == run.organization_id,
                RegulatoryMetricResult.bank_id == run.bank_id,
            )
        )
    }
    metrics = _scalar_metrics(run)
    return LiquidityMetricsRead(
        lcr_pct=metrics["lcr_pct"],
        lcr_status=statuses.get("lcr_pct", "red"),  # type: ignore[arg-type]
        nsfr_pct=metrics["nsfr_pct"],
        nsfr_status=statuses.get("nsfr_pct", "red"),  # type: ignore[arg-type]
        hqla_total_ghs=metrics["hqla_total_ghs"],
        net_outflows_30d_ghs=metrics["net_outflows_30d_ghs"],
        asf_total_ghs=metrics["asf_total_ghs"],
        rsf_total_ghs=metrics["rsf_total_ghs"],
        fx_funding_gap_ghs=metrics.get("fx_funding_gap_ghs"),
        fx_share_of_liabilities_pct=metrics.get("fx_share_of_liabilities_pct"),
        stressed_fx_funding_gap_ghs=metrics.get("stressed_fx_funding_gap_ghs"),
    )


def _stored_lines_by_section(
    db: Session, run: RegulatoryRun
) -> dict[str, list[LiquidityDashboardLineRead]]:
    items = db.scalars(
        select(RegulatoryLineItem)
        .where(
            RegulatoryLineItem.run_id == run.id,
            RegulatoryLineItem.organization_id == run.organization_id,
            RegulatoryLineItem.bank_id == run.bank_id,
        )
        .order_by(RegulatoryLineItem.position)
    )
    sections: dict[str, list[LiquidityDashboardLineRead]] = {}
    for item in items:
        sections.setdefault(item.section, []).append(
            LiquidityDashboardLineRead(
                line_code=item.line_code,
                description=item.description,
                exposure_amount=item.exposure_amount,
                rate_pct=item.rate_pct,
                weighted_amount=item.weighted_amount,
            )
        )
    return sections


def _stored_validations(db: Session, run: RegulatoryRun) -> list[RegulatoryValidationRead]:
    rows = db.scalars(
        select(RegulatoryValidation)
        .where(
            RegulatoryValidation.run_id == run.id,
            RegulatoryValidation.organization_id == run.organization_id,
            RegulatoryValidation.bank_id == run.bank_id,
        )
        .order_by(RegulatoryValidation.position)
    )
    validations = [RegulatoryValidationRead.model_validate(row) for row in rows]
    if run.module == MODULE_LIQUIDITY:
        # Correct historical disclosure only on the read projection: the stored
        # validation is immutable run evidence, including its assessed outcome.
        for item in validations:
            if item.rule_code in ("lcr_above_minimum", "nsfr_above_minimum"):
                item.message = item.message.replace(
                    "regulatory minimum", "governed monitoring threshold (Basel reference ratio)"
                )
    return validations


# Dashboard trends show a trailing window, not the bank's full period history. With
# 10 years of monthly history (~120 periods) and few stored runs, recomputing every
# period inline on each load cost ~600 queries / ~25s; a trailing year is both fast
# and a readable sparkline. The window is the last period in each of the trailing
# twelve calendar months plus the latest period (``period_windows``), so a daily
# feeder shows a year, not its last thirteen business days.
def _build_trend(
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    periods: list[BankReportingPeriod],
    *,
    batch: _LiquidityDashboardBatch | None = None,
) -> list[LiquidityTrendPointRead]:
    trend_periods = period_windows.trailing_month_end_window(periods)
    batch = batch or _prefetch_dashboard_batch(db, ctx, bank, trend_periods)
    points: list[LiquidityTrendPointRead] = []
    for period in trend_periods:
        run = batch.runs.get(period.id)
        if run is not None:
            metrics = _scalar_metrics(run)
            points.append(
                LiquidityTrendPointRead(
                    reporting_period_id=period.id,
                    label=period.label,
                    period_end=period.period_end,
                    lcr_pct=metrics["lcr_pct"],
                    nsfr_pct=metrics["nsfr_pct"],
                    stored=True,
                )
            )
            continue
        try:
            lcr, nsfr, _params = _compute_inline_from_batch(bank, period, batch)
        except LiquidityRunError:
            continue
        metrics = _metrics_from_results(lcr, nsfr)
        points.append(
            LiquidityTrendPointRead(
                reporting_period_id=period.id,
                label=period.label,
                period_end=period.period_end,
                lcr_pct=metrics.lcr_pct,
                nsfr_pct=metrics.nsfr_pct,
                refusals=metrics.refusals,
                stored=False,
            )
        )
    return points


def _prefetch_dashboard_batch(
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    periods: list[BankReportingPeriod],
    *,
    extra_period: BankReportingPeriod | None = None,
) -> _LiquidityDashboardBatch:
    candidates = period_windows.trailing_month_end_window(periods)
    if extra_period is not None and all(item.id != extra_period.id for item in candidates):
        candidates.append(extra_period)
    period_ids = [period.id for period in candidates]
    dates = [period.period_end for period in candidates]
    return _LiquidityDashboardBatch(
        runs=regulatory_dashboard_batching.latest_succeeded_baseline_runs(
            db,
            organization_id=ctx.organization_id,
            bank=bank,
            module=MODULE_LIQUIDITY,
            scenario_code=BASELINE_SCENARIO,
            reporting_period_ids=period_ids,
        ),
        facts=regulatory_dashboard_batching.facts_by_period(
            db,
            organization_id=ctx.organization_id,
            bank=bank,
            reporting_period_ids=period_ids,
            fact_groups=_LIQUIDITY_FACT_GROUPS,
        ),
        runoff=prefetch_active_params(
            db, ctx.organization_id, bank.jurisdiction_code, ParamLcrRunoffRate, dates
        ),
        nsfr=prefetch_active_params(
            db, ctx.organization_id, bank.jurisdiction_code, ParamNsfrWeight, dates
        ),
        thresholds=prefetch_active_params(
            db, ctx.organization_id, bank.jurisdiction_code, ParamCapitalThreshold, dates
        ),
        governed=regulatory_parameters.PrefetchedParameterResolver.load(
            # Calculation plane: this engine's run is sealed with
            # ``consume_parameter_provenance``, so its reads ARE that run's
            # governed-row provenance.
            db,
            bank,
            as_of_dates=dates,
            record=True,
        ),
    )


def _active_params_from_batch(
    batch: _LiquidityDashboardBatch, as_of: date
) -> _ActiveLiquidityParams:
    runoff_rows = batch.runoff.active_on(as_of)
    nsfr_rows = batch.nsfr.active_on(as_of)
    threshold_rows = batch.thresholds.active_on(as_of)
    outflow_rates: dict[str, Decimal] = {}
    inflow_rates: dict[str, Decimal] = {}
    for row in runoff_rows:
        target = outflow_rates if row.flow_direction == "outflow" else inflow_rates
        target[row.category] = Decimal(str(row.rate_pct))
    asf_weights: dict[str, Decimal] = {}
    rsf_weights: dict[str, Decimal] = {}
    for row in nsfr_rows:
        target = asf_weights if row.side == "asf" else rsf_weights
        target[row.category] = Decimal(str(row.weight_pct))
    return _ActiveLiquidityParams(
        outflow_rates=outflow_rates,
        inflow_rates=inflow_rates,
        asf_weights=asf_weights,
        rsf_weights=rsf_weights,
        thresholds={row.threshold_code: Decimal(str(row.value_pct)) for row in threshold_rows},
        hqla=batch.governed.resolve_hqla_parameters(as_of=as_of),
    )


def _compute_inline_from_batch(
    bank: Bank,
    period: BankReportingPeriod,
    batch: _LiquidityDashboardBatch,
    *,
    facts: Sequence[FinancialFactRow] | None = None,
) -> tuple[FigureResult[LcrResult], FigureResult[NsfrResult], LiquidityParams[Decimal | None]]:
    # ``facts`` overrides the batch's official rows for the period: current mode
    # passes the live plane, which the official spine may not carry yet.
    if facts is None:
        facts = batch.facts.get(period.id, [])
    if not facts:
        raise LiquidityRunError(
            "financial_facts_missing",
            "The reporting period has no financial facts to analyze.",
            {"reporting_period_id": str(period.id)},
        )
    active = _active_params_from_batch(batch, period.period_end)
    engine_params = _engine_params(active)
    engine_facts = tuple(_to_engine_fact(fact) for fact in facts)
    lcr, nsfr = compute_liquidity_results(engine_facts, engine_params, bank.organization_id)
    return lcr, nsfr, engine_params


def _compute_inline(
    db: Session, ctx: TenantContext, bank: Bank, period: BankReportingPeriod
) -> tuple[FigureResult[LcrResult], FigureResult[NsfrResult], LiquidityParams[Decimal | None]]:
    facts = _load_facts(db, ctx, bank, period)
    if not facts:
        raise LiquidityRunError(
            "financial_facts_missing",
            "The reporting period has no financial facts to analyze.",
            {"reporting_period_id": str(period.id)},
        )
    active = _load_active_params(db, ctx, bank, period.period_end)
    engine_params = _engine_params(active)
    engine_facts = tuple(_to_engine_fact(fact) for fact in facts)
    lcr, nsfr = compute_liquidity_results(engine_facts, engine_params, bank.organization_id)
    return lcr, nsfr, engine_params


def _compute_inline_or_409(  # noqa: PLR0913 - endpoint error boundary preserves named inputs
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    period: BankReportingPeriod,
    *,
    batch: _LiquidityDashboardBatch | None = None,
    facts: Sequence[FinancialFactRow] | None = None,
) -> tuple[FigureResult[LcrResult], FigureResult[NsfrResult], LiquidityParams[Decimal | None]]:
    try:
        return (
            _compute_inline_from_batch(bank, period, batch, facts=facts)
            if batch is not None
            else _compute_inline(db, ctx, bank, period)
        )
    except LiquidityRunError as exc:
        raise ModuleDataUnavailable(exc.code, exc.message) from exc


def current_input_hash(
    db: Session, ctx: TenantContext, bank: Bank, period: BankReportingPeriod
) -> str | None:
    """The baseline input hash of the current canonical state for this period.

    Built with the SAME snapshot + hash the immutable baseline run uses, so the
    freshness service can compare it against the latest official run's hash.
    """
    facts = _load_facts(db, ctx, bank, period)
    if not facts:
        return None
    active = _load_active_params(db, ctx, bank, period.period_end)
    currency_ladders = _currency_ladders(db, ctx, bank, period.period_end)
    snapshot = _build_snapshot(bank, period, BASELINE_SCENARIO, facts, active, {}, currency_ladders)
    return _snapshot_hash(snapshot)


def compute_liquidity_results(
    facts: Sequence[LiquidityFact], params: LiquidityParams[Decimal | None], tenant_id: str
) -> tuple[FigureResult[LcrResult], FigureResult[NsfrResult]]:
    """Return independent figures and emit privacy-safe operational diagnostics."""
    token = set_request_id(str(uuid4())) if get_request_id() == "-" else None
    try:
        try:
            figures = compute_liquidity(facts, params)
        except Exception:
            emit(
                Condition.CALCULATION_FAILED,
                "Calculation failed",
                severity="error",
                tenant_id=tenant_id,
                reason_code="unexpected_error",
                engine_version=ENGINE_VERSION,
            )
            raise
        for figure_id, result in (("lcr_pct", figures.lcr), ("nsfr_pct", figures.nsfr)):
            _emit_liquidity_refusal(result, figure_id, tenant_id, len(facts))
        return figures.lcr, figures.nsfr
    finally:
        if token is not None:
            reset_request_id(token)


def _emit_liquidity_refusal(
    result: FigureResult[LcrResult] | FigureResult[NsfrResult],
    figure_id: str,
    tenant_id: str,
    row_count: int,
) -> None:
    match result:
        case Refused(reason_code=code, rule_citation=citation, row_ref=positions):
            emit(
                Condition.CALCULATION_BLOCKED,
                "Calculation refused",
                tenant_id=tenant_id,
                reason_code=code,
                rule_citation=citation,
                row_ref=positions,
                row_count=row_count,
                figure_id=figure_id,
                engine_version=ENGINE_VERSION,
            )
        case Computed():
            pass


def _require_figure[ValueT](result: FigureResult[ValueT]) -> ValueT:
    """Only official runs require every filing figure to be computed."""
    match result:
        case Computed(value=value):
            return value
        case Refused(reason_code=code, detail=detail):
            raise LiquidityRunError(
                code,
                detail.reason if detail is not None else "The required figure cannot be computed.",
                refusal_payload(result).model_dump(mode="json"),
            )


def refusal_payload(result: Refused) -> FigureRefusalRead:
    return FigureRefusalRead(
        reason_code=result.reason_code,
        rule_citation=result.rule_citation,
        row_ref=result.row_ref,
        reason=result.detail.reason if result.detail is not None else None,
    )


def compute_live(
    db: Session, ctx: TenantContext, bank: Bank, period: BankReportingPeriod
) -> LiveModuleResult:
    """Compute the baseline live view from current facts without a RegulatoryRun."""
    current = load_current_facts(db, ctx, bank, _LIQUIDITY_FACT_GROUPS)
    facts = current.facts
    active = _load_active_params(db, ctx, bank, current.source_as_of_date)
    params = _engine_params(active)
    engine_facts = tuple(_to_engine_fact(fact) for fact in facts)
    lcr, nsfr = compute_liquidity_results(engine_facts, params, bank.organization_id)
    snapshot = current_snapshot(
        _build_snapshot(
            bank,
            period,
            BASELINE_SCENARIO,
            facts,
            active,
            {},
            _currency_ladders(db, ctx, bank, current.source_as_of_date),
        ),
        current.source_as_of_date,
    )
    view = _metrics_from_results(lcr, nsfr)
    serialized = cast(JsonObject, view.model_dump(mode="json"))
    # Explicit publication fields keep every live figure in the authority inventory.
    metrics: JsonObject = {
        "lcr_pct": serialized["lcr_pct"],
        "lcr_status": serialized["lcr_status"],
        "nsfr_pct": serialized["nsfr_pct"],
        "nsfr_status": serialized["nsfr_status"],
        "hqla_total_ghs": serialized["hqla_total_ghs"],
        "net_outflows_30d_ghs": serialized["net_outflows_30d_ghs"],
        "asf_total_ghs": serialized["asf_total_ghs"],
        "rsf_total_ghs": serialized["rsf_total_ghs"],
        "refusals": serialized["refusals"],
        "fx_funding_gap_ghs": serialized["fx_funding_gap_ghs"],
        "fx_share_of_liabilities_pct": serialized["fx_share_of_liabilities_pct"],
        "stressed_fx_funding_gap_ghs": serialized["stressed_fx_funding_gap_ghs"],
    }
    metrics = {key: value for key, value in metrics.items() if value is not None}
    status = "red" if view.refusals else worst_status(view.lcr_status, view.nsfr_status)
    findings = findings_from_validations(
        _validation_rows(lcr, nsfr, params, base_currency(bank)), status
    )
    return LiveModuleResult(
        metrics=metrics,
        status=status,
        input_hash=_snapshot_hash(snapshot),
        engine_version=ENGINE_VERSION,
        findings=findings,
        source_as_of_date=current.source_as_of_date,
    )


def _weighted_rows(items: list[RegulatoryLineItem], *, prefix: str) -> list[Bsd3WeightedRowRead]:
    return [
        Bsd3WeightedRowRead(
            row_code=f"{prefix}.{index}",
            description=item.description,
            balance=item.exposure_amount if item.exposure_amount is not None else _ZERO,
            rate_pct=item.rate_pct if item.rate_pct is not None else _ZERO,
            weighted_amount=item.weighted_amount,
        )
        for index, item in enumerate(items, start=1)
    ]


def _load_facts(
    db: Session, ctx: TenantContext, bank: Bank, period: BankReportingPeriod
) -> list[BankFinancialFact]:
    return list(
        db.scalars(
            select(BankFinancialFact)
            .where(
                BankFinancialFact.organization_id == ctx.organization_id,
                BankFinancialFact.bank_id == bank.id,
                BankFinancialFact.reporting_period_id == period.id,
                BankFinancialFact.fact_group.in_(_LIQUIDITY_FACT_GROUPS),
            )
            .order_by(BankFinancialFact.fact_group, BankFinancialFact.category)
        )
    )


def _to_engine_fact(fact: FinancialFactRow) -> LiquidityFact:
    return LiquidityFact(
        fact_group=fact.fact_group,
        category=fact.category,
        amount=Decimal(str(fact.amount)),
        hqla_level=fact.hqla_level,
        side=fact.attributes.get("side"),
        cash_derived=fact.attributes.get("source") == "cash",
    )


def filing_workbook_inputs(
    db: Session, ctx: TenantContext, bank: Bank, period: BankReportingPeriod
) -> dict[str, str]:
    """What the LCR calculation uses that the filed LCR tables do not show.

    Recorded on the package so its Excel workbook can recompute the capped inflows.
    """
    cap = _load_active_params(db, ctx, bank, period.period_end).thresholds.get("lcr_inflow_cap_pct")
    return {} if cap is None else {"lcr_inflow_cap_pct": str(cap)}


def _load_active_params(
    db: Session, ctx: TenantContext, bank: Bank, as_of: date
) -> _ActiveLiquidityParams:
    runoff_rows = get_active_params(
        db, ctx.organization_id, bank.jurisdiction_code, ParamLcrRunoffRate, as_of
    )
    nsfr_rows = get_active_params(
        db, ctx.organization_id, bank.jurisdiction_code, ParamNsfrWeight, as_of
    )
    threshold_rows = get_active_params(
        db, ctx.organization_id, bank.jurisdiction_code, ParamCapitalThreshold, as_of
    )
    outflow_rates: dict[str, Decimal] = {}
    inflow_rates: dict[str, Decimal] = {}
    for row in runoff_rows:
        target = outflow_rates if row.flow_direction == "outflow" else inflow_rates
        target[row.category] = Decimal(str(row.rate_pct))
    asf_weights: dict[str, Decimal] = {}
    rsf_weights: dict[str, Decimal] = {}
    for row in nsfr_rows:
        target = asf_weights if row.side == "asf" else rsf_weights
        target[row.category] = Decimal(str(row.weight_pct))
    thresholds = {row.threshold_code: Decimal(str(row.value_pct)) for row in threshold_rows}
    return _ActiveLiquidityParams(
        outflow_rates=outflow_rates,
        inflow_rates=inflow_rates,
        asf_weights=asf_weights,
        rsf_weights=rsf_weights,
        thresholds=thresholds,
        hqla=regulatory_parameters.resolve_hqla_parameters(db, bank, as_of=as_of),
    )


def _engine_params(active: _ActiveLiquidityParams) -> LiquidityParams[Decimal | None]:
    return LiquidityParams(
        outflow_rates=active.outflow_rates,
        inflow_rates=active.inflow_rates,
        asf_weights=active.asf_weights,
        rsf_weights=active.rsf_weights,
        inflow_cap_pct=active.thresholds.get("lcr_inflow_cap_pct"),
        lcr_min_pct=active.thresholds.get("lcr_min"),
        lcr_amber_floor_pct=active.thresholds.get("lcr_amber_floor"),
        nsfr_min_pct=active.thresholds.get("nsfr_min"),
        nsfr_amber_floor_pct=active.thresholds.get("lcr_amber_floor"),
        # HQLA haircuts + Level-2 caps come from the control plane, never from a
        # literal in the engine (enterprise audit P0-8). They are passed through
        # as resolved: an absent rate stays absent, and ``compute_lcr`` refuses
        # to weight an asset it cannot rate rather than counting it at face value.
        hqla_haircut_pct=active.hqla.haircut_pct,
        hqla_level2_cap_pct=active.hqla.level2_cap_pct,
        hqla_level2b_cap_pct=active.hqla.level2b_cap_pct,
    )


# --- Per-currency contractual ladders (Phase 2 item 2; FRM 16-17) -----------
#
# Five LMTD horizons in cedi equivalents from the canonical book — the same
# current-generation accepted/warning slice the LMT return derives from.
# The horizons and the bucket rule (``_LADDER_HORIZON_DAYS``,
# ``_ladder_bucket_index``: undated demand-natured items in the shortest
# bucket, other undated in the longest) are ``app.liquidity.domain.ladder``.
# Stringified and canonically ordered for the value-based input hash.
_CCY_ASSET_TYPES = ("LOAN", "SECURITY_HOLDING", "CASH", "INTERBANK_PLACEMENT", "OTHER_ASSET")
_CCY_LIABILITY_TYPES = ("DEPOSIT", "INTERBANK_BORROWING", "OTHER_LIABILITY")
_CCY_DERIVATIVES = ("DERIVATIVE", "FX_HEDGE", "INTEREST_RATE_SWAP")
_CCY_DEMAND_DEPOSITS = ("CURRENT", "CALL", "SAVINGS")
_CCY_STATUSES = ("accepted", "warning")


def _currency_ladders(
    db: Session, ctx: TenantContext, bank: Bank, as_of_date: date
) -> dict[str, dict[str, list[str] | str]]:
    records = db.execute(
        select(CanonicalPositionSnapshot, CanonicalPosition)
        .join(CanonicalPosition, CanonicalPositionSnapshot.position_id == CanonicalPosition.id)
        .where(
            CanonicalPositionSnapshot.organization_id == ctx.organization_id,
            CanonicalPositionSnapshot.bank_id == bank.id,
            CanonicalPositionSnapshot.as_of_date == as_of_date,
            CanonicalPositionSnapshot.superseded_by.is_(None),
            CanonicalPositionSnapshot.withdrawn_at.is_(None),
            CanonicalPositionSnapshot.validation_status.in_(_CCY_STATUSES),
            CanonicalPosition.position_type.in_(
                (*_CCY_ASSET_TYPES, *_CCY_LIABILITY_TYPES, *_CCY_DERIVATIVES)
            ),
        )
    ).all()
    base = base_currency(bank)
    buckets = len(_LADDER_HORIZON_DAYS)
    ladders: dict[str, dict[str, list[Decimal]]] = {}
    for snapshot, position in records:
        attributes = snapshot.attributes or {}
        raw = attributes.get("balance_ghs")
        if raw not in (None, ""):
            amount = Decimal(str(raw))
        elif position.currency == base:
            amount = Decimal(str(snapshot.balance or 0))
        else:
            # No ingested conversion: contributes zero, never a made-up rate
            # (mirrors fact_derivation and the LMT generator).
            continue
        kind = position.position_type
        if kind in _CCY_DERIVATIVES:
            side = "assets" if amount >= 0 else "liabilities"
            amount = abs(amount)
        elif kind in _CCY_ASSET_TYPES:
            side = "assets"
        else:
            side = "liabilities"
        on_demand = kind == "CASH" or (
            kind == "DEPOSIT"
            and (snapshot.deposit_account_type or "").upper() in _CCY_DEMAND_DEPOSITS
        )
        index = _ladder_bucket_index(snapshot.contractual_maturity, as_of_date, on_demand=on_demand)
        ladder = ladders.setdefault(
            position.currency,
            {
                "assets": [Decimal(0)] * buckets,
                "liabilities": [Decimal(0)] * buckets,
                "demand": [Decimal(0)],
            },
        )
        ladder[side][index] += amount
        if kind == "DEPOSIT" and on_demand:
            ladder["demand"][0] += amount
    return {
        currency: {
            "assets": [str(value) for value in ladder["assets"]],
            "liabilities": [str(value) for value in ladder["liabilities"]],
            "demand_liabilities": str(ladder["demand"][0]),
        }
        for currency, ladder in sorted(ladders.items())
    }


def _ladder_lists(ladder: dict[str, list[str] | str], key: str) -> list[Decimal]:
    values = ladder.get(key, [])
    assert isinstance(values, list)  # demand_liabilities is the only scalar key
    return [Decimal(value) for value in values]


def _currency_mismatch_limit(
    db: Session, ctx: TenantContext, bank: Bank, as_of: date
) -> Decimal | None:
    """Board per-currency mismatch limit (LMTD para 11(d)), when adopted —
    resolved for the tenant's institution class (docs/sdi.md §4.1), not pinned
    to the bank class."""
    klass = _resolve_institution_class(db, bank)
    rows = get_active_bank_params(
        db, ctx.organization_id, bank.id, bank.jurisdiction_code, ParamLiquidityThreshold, as_of
    )
    for row in rows:
        if row.institution_class == klass and row.threshold_code == "currency_mismatch_limit_pct":
            return Decimal(str(row.threshold_pct))
    return None


def _load_shocks(
    db: Session, ctx: TenantContext, bank: Bank, scenario_code: str, as_of: date
) -> dict[str, Decimal]:
    rows = get_active_params(
        db, ctx.organization_id, bank.jurisdiction_code, ParamStressShock, as_of
    )
    return {
        row.shock_key: Decimal(str(row.shock_value))
        for row in rows
        if row.module == MODULE_LIQUIDITY and row.scenario_code == scenario_code
    }


def _snapshot_fact(fact: FinancialFactRow) -> dict[str, object]:
    return {
        "fact_group": fact.fact_group,
        "category": fact.category,
        "amount": str(fact.amount),
        "hqla_level": fact.hqla_level,
        "side": fact.attributes.get("side"),
        "cash_derived": fact.attributes.get("source") == "cash",
    }


def _build_snapshot(  # noqa: PLR0913
    bank: Bank,
    period: BankReportingPeriod,
    scenario_code: str,
    facts: Sequence[FinancialFactRow],
    active: _ActiveLiquidityParams,
    shocks: dict[str, Decimal],
    currency_ladders: dict[str, dict[str, list[str] | str]],
) -> dict[str, Any]:
    return {
        "schema_version": INPUT_SCHEMA_VERSION,
        "module": MODULE_LIQUIDITY,
        "scenario_code": scenario_code,
        "bank_id": str(bank.id),
        "currency": bank.currency,
        "jurisdiction_code": bank.jurisdiction_code,
        "reporting_period": {
            "id": str(period.id),
            "label": period.label,
            "period_start": period.period_start.isoformat(),
            "period_end": period.period_end.isoformat(),
        },
        "as_of_date": period.period_end.isoformat(),
        "facts": sorted(
            (_snapshot_fact(fact) for fact in facts),
            key=lambda entry: json.dumps(entry, sort_keys=True),
        ),
        "parameters": _snapshot_parameters(active, facts),
        "shocks": _stringified(shocks),
        # v3: per-currency contractual ladders (five LMTD horizons, cedi
        # equivalents) — canonical keys sorted, values stringified.
        "currency_ladders": currency_ladders,
    }


def _snapshot_parameters(
    active: _ActiveLiquidityParams, facts: Sequence[FinancialFactRow]
) -> dict[str, Any]:
    """Governed inputs recorded in the hashed snapshot.

    The rule is the repo's value-based discipline: a parameter block joins the
    hash when the arithmetic CONSUMES it, not when the loader happens to query
    it (the CRM precedent in ``regulatory_forecasting._snapshot_parameters``).

    Forensic re-audit 2026-08-22 **D-7** corrected which side of that rule the
    HQLA haircuts fall on. The block used to join only when the book held a
    non-Level-1 asset, on the stated reasoning that *"a Level-1-only book takes a
    0% haircut"*. That reasoning read a governed control-plane row —
    ``hqla_l1_haircut_pct``, seeded ``0`` and ``confirmed`` to BCBS 238 ¶50 — as if
    it were a code constant. It is not: ``compute_lcr`` calls
    ``_hqla_haircut(params, "L1")`` for every Level-1 asset and REFUSES the run
    when it is unresolved, so the L1 rate is consumed by every book holding any
    HQLA at all. Governed to a non-zero value — by a supervisor, or by a board
    register override — every Level-1-only bank's filed LCR would have moved
    while its ``input_hash`` stood still, which is precisely what the hash exists
    to make impossible.

    So the haircut block now carries exactly the levels the engine will charge
    (:func:`_consumed_hqla_levels`, which mirrors the engine's own HQLA filter).
    The Level-2 **caps** stay conditional, because ``_compute_hqla`` resolves
    them only when a Level-2 asset is present: a Level-1-only book cannot bind
    either cap, is never blocked on an unseeded Level-2 rate, and is not hashed
    against one either.
    """
    parameters: dict[str, Any] = {
        "outflow_runoff_rates_pct": _stringified(active.outflow_rates),
        "inflow_rates_pct": _stringified(active.inflow_rates),
        "asf_weights_pct": _stringified(active.asf_weights),
        "rsf_weights_pct": _stringified(active.rsf_weights),
        "thresholds_pct": _stringified(active.thresholds),
    }
    consumed = _consumed_hqla_levels(facts)
    if consumed:
        parameters["hqla_haircuts_pct"] = _stringified(
            {level: rate for level, rate in active.hqla.haircut_pct.items() if level in consumed}
        )
    if consumed - {HQLA_LEVEL_1}:
        parameters["hqla_caps_pct"] = _stringified(
            {
                code: value
                for code, value in (
                    (regulatory_parameters.HQLA_LEVEL2_CAP_CODE, active.hqla.level2_cap_pct),
                    (regulatory_parameters.HQLA_LEVEL2B_CAP_CODE, active.hqla.level2b_cap_pct),
                )
                if value is not None
            }
        )
    return parameters


def _consumed_hqla_levels(facts: Sequence[FinancialFactRow]) -> set[str]:
    """The Basel levels ``compute_lcr`` will actually charge a haircut for.

    Mirrors the engine's own HQLA filter — the ``securities`` fact group with a
    stated level — and its normalisation, so the rates recorded in the hash are
    neither wider nor narrower than the ones the arithmetic reads. A holding
    whose level could not be established carries ``hqla_level=None``, is filtered
    out of the stock by ``compute_lcr``, and consumes no rate. A level outside
    the Basel taxonomy consumes none either: the engine raises
    ``UnclassifiedHqlaError`` on it, so no run — and no hash — exists.
    """
    levels = {
        (fact.hqla_level or "").strip().upper()
        for fact in facts
        if fact.fact_group == FACT_GROUP_SECURITIES and fact.hqla_level is not None
    }
    return levels & set(HQLA_LEVELS)


def _stringified(values: dict[str, Decimal]) -> dict[str, str]:
    return {key: str(value) for key, value in sorted(values.items())}


def _snapshot_hash(snapshot: dict[str, Any]) -> str:
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _pct_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _error_read(run: RegulatoryRun) -> RegulatoryRunErrorRead | None:
    if not run.error_code or not run.error_message:
        return None
    return RegulatoryRunErrorRead(
        code=run.error_code, message=run.error_message, details=run.error_details
    )


def _evidence_read(db: Session, run: RegulatoryRun) -> RunEvidenceRead:
    """The run's derived evidence standing (D-12), for any run read.

    Derived here rather than stored on ``regulatory_runs``: the run is
    append-only evidence, and a withdrawal is reversible, so a stored flag
    would mean two writes to sealed evidence and a permanently wrong answer if
    either were missed. See ``app/domain/authority/evidence.py``.
    """
    return RunEvidenceRead.model_validate(withdrawal_impact.run_evidence(db, run).to_dict())


def _read_summary(
    db: Session, run: RegulatoryRun, period_label: str, *, confidential: bool = False
) -> RegulatoryRunSummaryRead:
    policy = _REGULATORY_RUN_AUTHORIZATION.get(run.module)
    metrics = run.metrics
    if not confidential and policy is not None and policy.summary_metrics is not None:
        metrics = policy.summary_metrics(run)
    return RegulatoryRunSummaryRead(
        id=run.id,
        module=run.module,  # type: ignore[arg-type]
        scenario_code=run.scenario_code,  # type: ignore[arg-type]
        status=run.status,  # type: ignore[arg-type]
        reporting_period_id=run.reporting_period_id,
        period_label=period_label,
        engine_version=run.engine_version,
        input_hash=run.input_hash,
        metrics=metrics,
        error=_error_read(run),
        evidence=_evidence_read(db, run),
        created_at=run.created_at,
    )


#: Why a run's ``inputs`` are withheld from a reader below restricted VIEW.
#: One stable token so callers (and the dashboard fallback) can match it.
RESTRICTED_INPUTS_UNAVAILABLE_REASON = "restricted_view_required"
UNKNOWN_MODULE_INPUTS_UNAVAILABLE_REASON = "unknown_run_module"


class _RunInputAuthority:
    """Whether one reader may see the stored input snapshot of a run.

    Run inputs are the restricted tier of run content: the run detail stays
    readable at confidential VIEW, and the snapshot is served only to a reader
    who also holds the run module's restricted VIEW on the run's bank. The
    decision uses the same canonical run-module map as every other run
    surface, and denies closed — an evaluator that cannot answer has not said
    yes, and an unknown run module has no established authority. Probes are
    cached per run module on the instance, so a reader that constructs one
    authority per run read probes once per run, and a reader that shares one
    instance across a same-module batch probes once for the whole batch.
    """

    def __init__(self, db: Session, ctx: TenantContext, bank: Bank) -> None:
        self._db = db
        self._ctx = ctx
        self._bank = bank
        self._decisions: dict[str, bool] = {}

    def allows(self, run_module: str) -> bool:
        cached = self._decisions.get(run_module)
        if cached is not None:
            return cached
        module = run_authorization_module(run_module)
        if module is None:
            allowed = False
        else:
            decision = scoped_authorization.evaluate_bank_permission(
                self._db,
                self._ctx,
                self._bank,
                permission=Permission.VIEW,
                module=module,
                sensitivity=Sensitivity.RESTRICTED,
                surface=(
                    "regulatory_run_inputs_"
                    f"{_REGULATORY_RUN_AUTHORIZATION[run_module].surface_prefix}"
                ),
            )
            allowed = decision is not None and decision.allowed
        self._decisions[run_module] = allowed
        return allowed


def _inputs_fields(
    authority: _RunInputAuthority, run: RegulatoryRun
) -> tuple[dict[str, Any] | None, bool, str | None]:
    if authority.allows(run.module):
        return run.inputs, True, None
    reason = (
        RESTRICTED_INPUTS_UNAVAILABLE_REASON
        if run_authorization_module(run.module) is not None
        else UNKNOWN_MODULE_INPUTS_UNAVAILABLE_REASON
    )
    return None, False, reason


def run_inputs_fields(
    db: Session, ctx: TenantContext, bank: Bank, run: RegulatoryRun
) -> tuple[dict[str, Any] | None, bool, str | None]:
    """The stored inputs of one run for one reader, under the shared rule.

    Run-reading engines whose read schema embeds the stored snapshot ask here
    instead of restating the restricted-VIEW probe, so every run surface
    redacts through the one canonical run-module authority map.
    """

    return _inputs_fields(_RunInputAuthority(db, ctx, bank), run)


def _read_run(db: Session, ctx: TenantContext, bank: Bank, run: RegulatoryRun) -> RegulatoryRunRead:
    metric_results = list(
        db.scalars(
            select(RegulatoryMetricResult)
            .where(
                RegulatoryMetricResult.run_id == run.id,
                RegulatoryMetricResult.organization_id == run.organization_id,
                RegulatoryMetricResult.bank_id == run.bank_id,
            )
            .order_by(RegulatoryMetricResult.position)
        )
    )
    line_items = list(
        db.scalars(
            select(RegulatoryLineItem)
            .where(
                RegulatoryLineItem.run_id == run.id,
                RegulatoryLineItem.organization_id == run.organization_id,
                RegulatoryLineItem.bank_id == run.bank_id,
            )
            .order_by(RegulatoryLineItem.position)
        )
    )
    validations = _stored_validations(db, run)
    inputs, inputs_available, inputs_unavailable_reason = _inputs_fields(
        _RunInputAuthority(db, ctx, bank), run
    )
    return RegulatoryRunRead(
        id=run.id,
        organization_id=run.organization_id,
        bank_id=run.bank_id,
        reporting_period_id=run.reporting_period_id,
        module=run.module,  # type: ignore[arg-type]
        scenario_code=run.scenario_code,  # type: ignore[arg-type]
        status=run.status,  # type: ignore[arg-type]
        engine_version=run.engine_version,
        input_schema_version=run.input_schema_version,
        output_schema_version=run.output_schema_version,
        input_hash=run.input_hash,
        inputs=inputs,
        inputs_available=inputs_available,
        inputs_unavailable_reason=inputs_unavailable_reason,
        metrics=run.metrics,
        assumption_provenance=run.assumption_provenance,
        started_at=run.started_at,
        completed_at=run.completed_at,
        error=_error_read(run),
        metric_results=[RegulatoryMetricResultRead.model_validate(item) for item in metric_results],
        line_items=[RegulatoryLineItemRead.model_validate(item) for item in line_items],
        validations=validations,
        evidence=_evidence_read(db, run),
        created_by=run.created_by,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


def _run_or_404(db: Session, ctx: TenantContext, bank_id: str, run_id: UUID) -> RegulatoryRun:
    run = db.scalar(
        select(RegulatoryRun).where(
            RegulatoryRun.id == run_id,
            RegulatoryRun.organization_id == ctx.organization_id,
            RegulatoryRun.bank_id == bank_id,
        )
    )
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Regulatory run not found."
        )
    return run


def _latest_succeeded_baseline_run(
    db: Session, ctx: TenantContext, bank: Bank, reporting_period_id: UUID
) -> RegulatoryRun | None:
    return db.scalar(
        select(RegulatoryRun)
        .where(
            RegulatoryRun.organization_id == ctx.organization_id,
            RegulatoryRun.bank_id == bank.id,
            RegulatoryRun.reporting_period_id == reporting_period_id,
            RegulatoryRun.module == MODULE_LIQUIDITY,
            RegulatoryRun.scenario_code == BASELINE_SCENARIO,
            RegulatoryRun.status == "succeeded",
        )
        .order_by(RegulatoryRun.created_at.desc(), RegulatoryRun.id.desc())
        .limit(1)
    )


def _list_periods_ascending(
    db: Session, ctx: TenantContext, bank: Bank
) -> list[BankReportingPeriod]:
    return list(
        db.scalars(
            select(BankReportingPeriod)
            .where(
                BankReportingPeriod.organization_id == ctx.organization_id,
                BankReportingPeriod.bank_id == bank.id,
            )
            .order_by(BankReportingPeriod.period_end)
        )
    )


def _get_period_or_404(
    db: Session, ctx: TenantContext, bank: Bank, period_id: UUID
) -> BankReportingPeriod:
    period = db.scalar(
        select(BankReportingPeriod).where(
            BankReportingPeriod.id == period_id,
            BankReportingPeriod.organization_id == ctx.organization_id,
            BankReportingPeriod.bank_id == bank.id,
        )
    )
    if period is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Reporting period not found."
        )
    return period


def _require_actor(ctx: TenantContext) -> None:
    if ctx.actor_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="X-User-Id header is required."
        )


def liquidity_breach_multiplier(  # noqa: PLR0914 - one bounded frontier search
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    period: BankReportingPeriod,
    scenario_code: str = "combined",
) -> dict[str, Any]:
    """Reverse stress (Phase 2 item 4): the smallest severity multiplier k at
    which the LCR breaches its minimum, scaling the named scenario's shocks.

    k interpolates between baseline parameters (k=0) and the configured
    scenario (k=1), extrapolating beyond: run-off rates move linearly from
    the base rate toward the shocked rate (capped at 100), the inflow
    multiplier from 1 toward the shocked multiplier (floored at 0), and the
    HQLA haircut linearly (capped at 100). Behavioural/FX keys do not enter
    the LCR and are excluded. Deterministic bisection to 0.05 precision over
    k in (0, 5]; inline computation, no stored runs per probe.
    """
    facts = _load_facts(db, ctx, bank, period)
    if not facts:
        raise LiquidityRunError(
            "financial_facts_missing",
            "The reporting period has no financial facts to analyze.",
            {"reporting_period_id": str(period.id)},
        )
    active = _load_active_params(db, ctx, bank, period.period_end)
    shocks = _load_shocks(db, ctx, bank, scenario_code, period.period_end)
    if not shocks:
        raise LiquidityRunError(
            "missing_parameter",
            f"No liquidity stress shocks are configured for scenario '{scenario_code}'.",
            {"scenario_code": scenario_code},
        )
    engine_facts = tuple(_to_engine_fact(fact) for fact in facts)
    engine_params = _engine_params(active)
    hundred = Decimal("100")
    one = Decimal("1")

    def scaled_shocks(k: Decimal) -> dict[str, Decimal]:
        scaled: dict[str, Decimal] = {}
        for key, value in shocks.items():
            if key.startswith("runoff:"):
                base = engine_params.outflow_rates.get(key.removeprefix("runoff:"), _ZERO)
                scaled[key] = min(hundred, max(_ZERO, base + (value - base) * k))
            elif key == "inflow_multiplier":
                scaled[key] = max(_ZERO, one + (value - one) * k)
            elif key == "hqla_securities_haircut_pct":
                scaled[key] = min(hundred, max(_ZERO, value * k))
            # fx_depreciation_pct / nmd_runoff:* never reach the fact engine.
        return scaled

    def lcr_at(k: Decimal) -> Decimal | None:
        stressed_facts, stressed_params = apply_liquidity_stress(
            scenario_code, engine_facts, engine_params, scaled_shocks(k)
        )
        try:
            result = compute_lcr_result(stressed_facts, stressed_params)
        except Exception:
            emit(
                Condition.CALCULATION_FAILED,
                "Calculation failed",
                severity="error",
                tenant_id=bank.organization_id,
                reason_code="unexpected_error",
                engine_version=ENGINE_VERSION,
            )
            raise
        _emit_liquidity_refusal(result, "lcr_pct", bank.organization_id, len(stressed_facts))
        if isinstance(result, Refused) and result.reason_code == "non_positive_denominator":
            return None
        return _require_figure(result).lcr_pct

    minimum = engine_params.lcr_min_pct
    if minimum is None:
        raise LiquidityRunError("missing_parameter", "The LCR minimum is not configured.")
    k_max = Decimal("5")
    precision = Decimal("0.05")
    lcr_max = lcr_at(k_max)
    baseline_lcr = lcr_at(_ZERO)
    if lcr_max is None or lcr_max >= minimum:
        return {
            "breached": False,
            "scenario_code": scenario_code,
            "lcr_min_pct": str(minimum),
            "baseline_lcr_pct": str(baseline_lcr) if baseline_lcr is not None else None,
            "lcr_at_k_max_pct": str(lcr_max) if lcr_max is not None else None,
            "k_max": str(k_max),
        }
    low, high = _ZERO, k_max
    while high - low > precision:
        mid = (low + high) / 2
        value = lcr_at(mid)
        if value is not None and value < minimum:
            high = mid
        else:
            low = mid
    frontier = high.quantize(precision)
    frontier_lcr = lcr_at(frontier)
    return {
        "breached": True,
        "scenario_code": scenario_code,
        "lcr_min_pct": str(minimum),
        "baseline_lcr_pct": str(baseline_lcr) if baseline_lcr is not None else None,
        "breach_multiplier": str(frontier),
        "lcr_at_breach_pct": str(frontier_lcr) if frontier_lcr is not None else None,
    }
