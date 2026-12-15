"""A capital ratio is never filed against a minimum weaker than the rule in force."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from app.reporting.models.packages import RegulatoryPackage
from app.reporting.service import validation
from app.reporting.service.gateway_catalog import definition_for

GOVERNED = {
    "cet1_min": Decimal("6.5"),
    "tier1_min": Decimal("8"),
    "car_min": Decimal("13"),
    "leverage_min": Decimal("6"),
}


def _findings(monkeypatch: pytest.MonkeyPatch, code: str, minimum: str) -> list[dict[str, str]]:
    def resolve(_db: object, _bank: object, param: str, **_: object) -> SimpleNamespace | None:
        value = GOVERNED.get(param)
        return None if value is None else SimpleNamespace(normalized_value=value)

    monkeypatch.setattr(validation.regulatory_parameters, "try_resolve", resolve)
    row = {"code": code, "description": "Leverage Ratio", "minimum_pct": minimum}
    package = SimpleNamespace(
        bank_id="BK-TEST",
        reporting_date=date(2026, 6, 30),
        snapshot={"sections": [{"code": "capital_ratios", "rows": [row]}]},
    )
    return validation._minimum_findings(  # noqa: SLF001
        cast(Session, Mock()), cast(RegulatoryPackage, package)
    )


def test_a_minimum_weaker_than_the_rule_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    (finding,) = _findings(monkeypatch, "12.4", "3.000000")
    assert finding["severity"] == "ERROR"
    assert "minimum of 3%" in finding["detail"]
    assert "2026-06-30 is 6%" in finding["detail"]


@pytest.mark.parametrize("minimum", ["6.000000", "7.5"])
def test_the_rule_itself_or_a_stricter_board_minimum_passes(
    monkeypatch: pytest.MonkeyPatch, minimum: str
) -> None:
    assert _findings(monkeypatch, "12.4", minimum) == []


def test_ratio_section_is_published_in_percent() -> None:
    definition = definition_for("CAR-RWA")
    assert definition is not None
    units = {section.code: section.unit for section in definition.sections}
    assert units["capital_ratios"] == "percent"
    assert units["credit_rwa"] == "units"
