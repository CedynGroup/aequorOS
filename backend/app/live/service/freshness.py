"""Governance filing drift: does current live data lead the last official run?

For each module it compares the current baseline input hash (from the upserted
``live_metrics`` row, or recomputed with the module's own ``current_input_hash``)
against the latest succeeded official ``RegulatoryRun.input_hash``. A module is
stale when the hashes differ or no official run exists yet — i.e. current data
has moved on since the last regulatory filing run.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from app.api.deps import TenantContext
from app.identity.public import Bank, get_bank_or_404
from app.live.models.live import LiveMetric
from app.live.models.regulatory import BankReportingPeriod
from app.live.models.regulatory_run import RegulatoryRun
from app.live.schemas.live import BankFreshnessRead, FreshnessModuleRead
from app.live.service import live_access
from app.models import ImpliedRatingRun

# The scenario whose immutable run carries the comparable baseline input hash.
_BASELINE_SCENARIO = {
    "liquidity": "baseline",
    "capital": "baseline",
    "credit": "baseline",
    "irr": "baseline",
    "fx": "baseline",
    "ftp": "baseline",
    "forecast": "base",
}
_HashFn = Callable[[Session, TenantContext, Bank, BankReportingPeriod], str | None]

_MODULES = ("liquidity", "capital", "credit", "irr", "fx", "ftp", "rating", "forecast")


def get_bank_freshness(
    db: Session,
    ctx: TenantContext,
    bank_id: str,
    reporting_period_id: UUID | None = None,
    *,
    module_authority: Literal["tenant_bindings", "staff_board"] = "tenant_bindings",
) -> BankFreshnessRead:
    from app.capital.service import (  # noqa: PLC0415 - engines consume live contracts
        regulatory_capital,
    )
    from app.credit.service import (  # noqa: PLC0415 - engines consume live contracts
        regulatory_credit,
    )
    from app.ftp import service as regulatory_ftp  # noqa: PLC0415 - engines consume live contracts
    from app.fx import service as regulatory_fx  # noqa: PLC0415 - engines consume live contracts
    from app.irrbb.service import regulatory_irr  # noqa: PLC0415 - engines consume live contracts
    from app.liquidity.service import (  # noqa: PLC0415 - engines consume live contracts
        regulatory_liquidity,
    )
    from app.rating.service import implied_rating  # noqa: PLC0415 - engines consume live contracts

    hash_functions: dict[str, _HashFn] = {
        "liquidity": regulatory_liquidity.current_input_hash,
        "capital": regulatory_capital.current_input_hash,
        "credit": regulatory_credit.current_input_hash,
        "irr": regulatory_irr.current_input_hash,
        "fx": regulatory_fx.current_input_hash,
        "ftp": regulatory_ftp.current_input_hash,
        "rating": implied_rating.current_input_hash,
    }

    bank = get_bank_or_404(db, ctx, bank_id)
    period = _resolve_period(db, ctx, bank, reporting_period_id)
    if period is None:
        return BankFreshnessRead(
            bank_id=bank.id,
            reporting_period_id=None,
            period_label=None,
            modules=[],
            is_stale=False,
        )

    # Live state is bank/module scoped. The selected period here is used only
    # to choose the historical official run to compare, never to choose live
    # ALM data.
    live_rows = {
        row.module: row
        for row in db.scalars(
            select(LiveMetric)
            .options(
                load_only(
                    LiveMetric.module, LiveMetric.computed_from_input_hash, LiveMetric.computed_at
                )
            )
            .where(
                LiveMetric.organization_id == ctx.organization_id,
                LiveMetric.bank_id == bank.id,
            )
        )
    }

    # The caller's module set. The default (and every tenant caller) evaluates
    # the same per-module VIEW bindings the live summary gates with: one
    # complete active binding per module, unknown names default-deny, and an
    # unauthorized module never triggers its engine hash computation or
    # official-run lookup. See docs/live_enforcement_rollout.md.
    # ``staff_board`` is selected ONLY by the operator plane's tenants board
    # behind its existing staff route gate: the staff seat is not a tenant
    # principal, holds no tenant binding, and reads the whole institution by
    # construction (the examiner-seat exclusion precedent) — no tenant grant
    # is created and the tenant path's None-actor denial is untouched.
    if module_authority == "staff_board":
        allowed = list(_MODULES)
    else:
        allowed = live_access.allowed_modules(db, ctx, bank, _MODULES, surface="bank_freshness")

    modules: list[FreshnessModuleRead] = []
    any_stale = False
    for module in allowed:
        live_row = live_rows.get(module)
        if live_row is not None:
            live_hash = live_row.computed_from_input_hash
            computed_at = live_row.computed_at
        else:
            hash_fn = hash_functions.get(module)
            live_hash = hash_fn(db, ctx, bank, period) if hash_fn is not None else None
            computed_at = None

        if module == "rating":
            official_rating = _latest_official_rating(db, ctx, bank, period)
            official_hash = official_rating.input_hash if official_rating is not None else None
            official_run_at = official_rating.completed_at if official_rating is not None else None
        else:
            official_run = _latest_official_run(db, ctx, bank, period, module)
            official_hash = official_run.input_hash if official_run is not None else None
            official_run_at = (
                (official_run.completed_at or official_run.created_at)
                if official_run is not None
                else None
            )
        is_stale = official_hash is None or live_hash != official_hash
        any_stale = any_stale or is_stale
        modules.append(
            FreshnessModuleRead(
                module=module,  # type: ignore[arg-type]
                live_hash=live_hash,
                official_run_hash=official_hash,
                is_stale=is_stale,
                computed_at=computed_at,
                official_run_at=official_run_at,
            )
        )

    return BankFreshnessRead(
        bank_id=bank.id,
        reporting_period_id=period.id,
        period_label=period.label,
        modules=modules,
        is_stale=any_stale,
    )


def _latest_official_run(
    db: Session,
    ctx: TenantContext,
    bank: Bank,
    period: BankReportingPeriod,
    module: str,
) -> RegulatoryRun | None:
    return db.scalar(
        select(RegulatoryRun)
        # A run carries its whole input and result documents; only the hash and dates matter.
        .options(
            load_only(
                RegulatoryRun.input_hash, RegulatoryRun.completed_at, RegulatoryRun.created_at
            )
        )
        .where(
            RegulatoryRun.organization_id == ctx.organization_id,
            RegulatoryRun.bank_id == bank.id,
            RegulatoryRun.reporting_period_id == period.id,
            RegulatoryRun.module == module,
            RegulatoryRun.scenario_code == _BASELINE_SCENARIO[module],
            RegulatoryRun.status == "succeeded",
        )
        .order_by(RegulatoryRun.created_at.desc(), RegulatoryRun.id.desc())
        .limit(1)
    )


def _latest_official_rating(
    db: Session, ctx: TenantContext, bank: Bank, period: BankReportingPeriod
) -> ImpliedRatingRun | None:
    return db.scalar(
        select(ImpliedRatingRun)
        .options(load_only(ImpliedRatingRun.input_hash, ImpliedRatingRun.completed_at))
        .where(
            ImpliedRatingRun.organization_id == ctx.organization_id,
            ImpliedRatingRun.bank_id == bank.id,
            ImpliedRatingRun.reporting_period_id == period.id,
            ImpliedRatingRun.status == "succeeded",
        )
        .order_by(ImpliedRatingRun.completed_at.desc(), ImpliedRatingRun.id.desc())
        .limit(1)
    )


def _resolve_period(
    db: Session, ctx: TenantContext, bank: Bank, reporting_period_id: UUID | None
) -> BankReportingPeriod | None:
    if reporting_period_id is not None:
        period = db.scalar(
            select(BankReportingPeriod).where(
                BankReportingPeriod.id == reporting_period_id,
                BankReportingPeriod.organization_id == ctx.organization_id,
                BankReportingPeriod.bank_id == bank.id,
            )
        )
        if period is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Reporting period not found."
            )
        return period
    return db.scalar(
        select(BankReportingPeriod)
        .where(
            BankReportingPeriod.organization_id == ctx.organization_id,
            BankReportingPeriod.bank_id == bank.id,
        )
        .order_by(BankReportingPeriod.period_end.desc())
        .limit(1)
    )
