"""The formula workbook with its calculations in the return's own tabs.

A package stamped ``workbook_layout = "live_formulas"`` files a workbook whose
figures are Excel formulas in the tabs a reader opens, not values with a
separate "Working Calculations" sheet. A formula is written only when it
reproduces the sealed figure, and the Formula Check tab recalculates every one.

These tests recalculate the workbook independently with ``WorkbookEvaluator``
rather than trusting the results the exporter saved, then check that the saved
results agree (a viewer that does not recalculate shows the saved ones).

Rendered from the frozen packages under ``tests/fixtures/pre_p0_packages``.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from app.reporting.service.bog_forms.formulas import WorkbookEvaluator
from app.reporting.service.exports.xlsx import render_xlsx
from app.reporting.service.registry import get_definition
from app.reporting.service.templates import (
    WORKBOOK_INPUTS_KEY,
    WORKBOOK_LAYOUT_KEY,
    WORKBOOK_LIVE_FORMULAS,
    build_rendered_return,
    get_template,
)

FIXTURES = Path(__file__).parents[2] / "fixtures" / "pre_p0_packages"
GENERATED_AT = datetime(2026, 12, 14, tzinfo=UTC)
CHECK_TAB = "Formula Check"
SUPPORT_TABS = {CHECK_TAB, "Inputs"}

#: CAR-RWA reads values no tab shows (leverage exposure, booked provisions and
#: the Tier 2 cap). The generator records them; the frozen fixture predates that.
CAR_INPUTS = {
    "leverage_exposure_ghs": "2560000000",
    "general_provisions_line": "6.1",
    "general_provisions_booked_ghs": "15000000",
    "tier2_gp_cap_pct_credit_rwa": "1.25",
}


def _render(code: str, *, layout: bool = True) -> bytes:
    record = json.loads((FIXTURES / f"{code}.json").read_text())
    snapshot: dict[str, Any] = record["snapshot"]
    metadata = snapshot.setdefault("metadata", {})
    metadata["formula_workbook"] = "filed"
    if layout:
        metadata[WORKBOOK_LAYOUT_KEY] = WORKBOOK_LIVE_FORMULAS
    if code == "CAR-RWA":
        metadata[WORKBOOK_INPUTS_KEY] = CAR_INPUTS
    definition = get_definition(code)
    assert definition is not None
    template = get_template(definition.template_id)
    assert template is not None
    rendered = build_rendered_return(
        template,
        snapshot,
        record.get("source_runs", []),
        package_id="00000000-0000-0000-0000-000000000001",
        package_version=1,
    )
    return render_xlsx(rendered, generated_at=GENERATED_AT, working_copy=True, snapshot=snapshot)


def _formulas(payload: bytes) -> tuple[Any, WorkbookEvaluator]:
    workbook = load_workbook(io.BytesIO(payload), data_only=False)
    formulas: dict[tuple[str, str], str] = {}
    values: dict[tuple[str, str], Any] = {}
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    formulas[(sheet.title, cell.coordinate)] = str(cell.value)
                elif cell.value is not None:
                    values[(sheet.title, cell.coordinate)] = cell.value
    return workbook, WorkbookEvaluator(formulas, values)


def _check_cells(workbook: Any) -> list[str]:
    sheet = workbook[CHECK_TAB]
    return [
        cell.coordinate
        for row in sheet.iter_rows()
        for cell in row
        if cell.data_type == "f" and '"MATCH"' in str(cell.value)
    ]


@pytest.mark.parametrize("code", ["CAR-RWA", "IRRBB-PILOT", "SDI-STRESS-ANNUAL", "STRESS-PACK"])
def test_every_formula_recalculates_to_the_filed_figure(code: str) -> None:
    payload = _render(code)
    workbook, evaluator = _formulas(payload)
    checks = _check_cells(workbook)
    assert checks, f"{code}: the Formula Check tab lists its formulas"
    verdicts = {coordinate: evaluator.value(CHECK_TAB, coordinate) for coordinate in checks}
    assert set(verdicts.values()) == {"MATCH"}, verdicts

    # A viewer that does not recalculate shows the saved results: every formula
    # in the return's tabs carries one, and it agrees with the recalculation.
    saved = load_workbook(io.BytesIO(payload), data_only=True)
    for sheet in workbook.worksheets:
        if sheet.title in SUPPORT_TABS:
            continue
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type != "f":
                    continue
                stored = saved[sheet.title].cell(row=cell.row, column=cell.column).value
                assert stored is not None, f"{code} {sheet.title}!{cell.coordinate} has no result"
                computed = evaluator.value(sheet.title, cell.coordinate)
                if isinstance(computed, int | float) and not isinstance(computed, bool):
                    assert float(str(stored)) == pytest.approx(float(computed), rel=1e-9, abs=1e-6)
                else:
                    assert stored == computed


def test_every_capital_tab_carries_its_own_calculations() -> None:
    workbook, _ = _formulas(_render("CAR-RWA"))
    assert "Working Calculations" not in workbook.sheetnames
    counts = {
        sheet.title: sum(1 for row in sheet.iter_rows() for cell in row if cell.data_type == "f")
        for sheet in workbook.worksheets
        if sheet.title not in SUPPORT_TABS
    }
    without = [title for title, count in counts.items() if count == 0 and title != "Cover"]
    # Every schedule with figures calculates them; only descriptive tabs may not.
    assert len(without) <= 2, counts
    for needle in ("Common Equity", "Credit", "Market", "Operational"):
        assert any(needle.lower() in title.lower() and n > 0 for title, n in counts.items()), (
            needle,
            counts,
        )
    assert "Inputs" in workbook.sheetnames


def test_a_package_without_the_stamp_keeps_its_working_calculations_sheet() -> None:
    """D-021: a package generated before the layout re-exports as it was."""
    workbook, _ = _formulas(_render("CAR-RWA", layout=False))
    assert "Working Calculations" in workbook.sheetnames
    assert CHECK_TAB not in workbook.sheetnames
