"""Live formulas inside every calculating tab of a return's Excel workbook.

A package generated since 2026-12-14 carries the stamp
``metadata.workbook_layout = "live_formulas"``. Its formula workbook calculates IN
the report tabs: each weighted amount, subtotal, total and ratio is a formula over
the cells it is computed from, in the same tab or another one. Figures the return
is given (balances, rates, limits) stay numbers.

A formula never changes a filed figure. Each one is evaluated against the return's
sealed values first and is written only if it reproduces them; otherwise the cell
keeps the sealed number and the ``Formula Check`` tab shows the difference. The
result of every formula is saved beside it (:func:`with_saved_results`), so a
viewer that does not calculate still shows the figures.

Rules are keyed by snapshot section code, so every return that carries a section
gets the same arithmetic. Formulas keep to the vocabulary
``bog_forms.formulas.WorkbookEvaluator`` reads, which is what proves them.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Final, cast
from xml.sax.saxutils import escape

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string
from openpyxl.worksheet.worksheet import Worksheet

from app.reporting.service.bog_forms.formulas import (
    UnsupportedFormulaError,
    WorkbookEvaluator,
    evaluate,
    tokenize,
)
from app.reporting.service.templates import (
    WORKBOOK_INPUTS_KEY,
)

_HEADER_FILL = PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid")
_TOTAL_FILL = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
_GHS_FORMAT = "#,##0;(#,##0)"
_PCT_FORMAT = "0.00"
_NUMBER_FORMAT = "#,##0.00;(#,##0.00)"
_THOUSAND = Decimal(1000)
#: One cedi on a GHS '000 figure, a ten-thousandth of a percentage point, and a
#: hundredth on figures stated unscaled; plus a relative allowance because weighted
#: amounts were computed from rates held to six decimals.
_TOLERANCE: Final[dict[str, float]] = {
    _GHS_FORMAT: 0.001,
    _PCT_FORMAT: 0.0001,
    _NUMBER_FORMAT: 0.01,
}
_RELATIVE_TOLERANCE = 1e-8

_CellKey = tuple[str, str]
_CellValue = float | str | bool | None


def _metadata(snapshot: Mapping[str, object] | None) -> dict[str, object]:
    metadata = (snapshot or {}).get("metadata")
    return cast("dict[str, object]", metadata) if isinstance(metadata, dict) else {}


def _decimal(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _quoted(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


@dataclass(frozen=True)
class Table:
    """One report tab: where its columns and lines sit on the sheet."""

    sheet: Worksheet
    columns: Mapping[str, int]
    codes: tuple[str, ...]
    first_row: int
    total_row: int | None

    @property
    def rows(self) -> list[int]:
        return [self.first_row + offset for offset in range(len(self.codes))]

    def row(self, code: str) -> int | None:
        return self.first_row + self.codes.index(code) if code in self.codes else None

    def code_at(self, row: int) -> str:
        return self.codes[row - self.first_row]

    def at(self, key: str, row: int | None) -> str | None:
        column = self.columns.get(key)
        return None if column is None or row is None else f"{get_column_letter(column)}{row}"

    def ref(self, key: str, row: int | None) -> str | None:
        """The cell as another tab names it."""
        cell = self.at(key, row)
        return None if cell is None else f"{_quoted(self.sheet.title)}!{cell}"

    def line(self, code: str, key: str = "value") -> str | None:
        return self.ref(key, self.row(code))

    def column(self, key: str, rows: list[int] | None = None) -> str | None:
        """``SUM`` over consecutive lines of one column (every line by default)."""
        chosen = self.rows if rows is None else rows
        if key not in self.columns or not chosen:
            return None
        return f"SUM({self.at(key, chosen[0])}:{self.at(key, chosen[-1])})"


@dataclass(frozen=True)
class _Formula:
    table: Table
    key: str
    row: int
    text: str
    how: str

    @property
    def cell(self) -> _CellKey:
        return (self.table.sheet.title, str(self.table.at(self.key, self.row)))


@dataclass
class _Plan:
    """The formulas the rules propose, and the inputs they ask for."""

    workbook: Workbook
    tables: Mapping[str, Table]
    metadata: Mapping[str, object]
    totals: Mapping[str, object]
    input_sheet_title: str
    proposed: dict[_CellKey, _Formula] = field(default_factory=lambda: {})
    _inputs: dict[str, str] = field(default_factory=lambda: {})
    _input_sheet: Worksheet | None = None

    def table(self, code: str) -> Table | None:
        return self.tables.get(code)

    def recorded(self, key: str) -> object:
        inputs = self.metadata.get(WORKBOOK_INPUTS_KEY)
        return cast("dict[str, object]", inputs).get(key) if isinstance(inputs, dict) else None

    def put(  # noqa: PLR0913 - one formula, fully described
        self,
        table: Table,
        key: str,
        row: int | None,
        template: str | None,
        how: str,
        **refs: str | None,
    ) -> None:
        """Propose ``template`` for one cell.

        ``{name}`` is a keyword reference if one is given, otherwise that column on
        the same line. A formula that needs something this return does not show is
        not proposed, and a cell the return leaves blank stays blank.
        """
        if template is None or row is None or key not in table.columns:
            return
        if table.sheet.cell(row=row, column=table.columns[key]).value is None:
            return
        names: set[str] = set(re.findall(r"\{(\w+)\}", template))
        found = {name: refs[name] if name in refs else table.at(name, row) for name in names}
        if any(ref is None for ref in found.values()):
            return
        # A blank or a worded cell ("Not modelled") is not a number: Excel would
        # answer #VALUE! or read the blank as 0. ``SUM`` passes over both.
        if not template.startswith("SUM(") and not all(
            self._is_number(str(ref), table.sheet) for ref in found.values()
        ):
            return
        formula = _Formula(table, key, row, "=" + template.format(**found), how)
        self.proposed.setdefault(formula.cell, formula)

    def _is_number(self, ref: str, own: Worksheet) -> bool:
        title, _, cell = ref.rpartition("!")
        sheet = own
        if title:
            sheet = cast(Worksheet, self.workbook[title[1:-1].replace("''", "'")])
        column, row = coordinate_from_string(cell)
        target = sheet.cell(row=row, column=column_index_from_string(column))
        value: object = target.value
        return target.data_type in {"n", "f"} and value is not None

    def each(self, table: Table, key: str, template: str, how: str, **refs: str | None) -> None:
        for row in table.rows:
            self.put(table, key, row, template, how, **refs)

    def total(self, table: Table, key: str = "value", how: str = "Sum of the lines") -> None:
        self.put(table, key, table.total_row, table.column(key), how)

    def input(self, key: str, label: str, value: object, number_format: str) -> str | None:
        """A cell on the Inputs tab, or ``None`` when the return records no value."""
        if key in self._inputs:
            return self._inputs[key]
        number = _decimal(value)
        if number is None:
            return None
        sheet = self._inputs_tab()
        row = sheet.max_row + 1
        sheet.cell(row=row, column=1, value=label)
        sheet.cell(row=row, column=2, value=number).number_format = number_format
        ref = f"{_quoted(sheet.title)}!B{row}"
        self._inputs[key] = ref
        return ref

    def _inputs_tab(self) -> Worksheet:
        if self._input_sheet is None:
            sheet = cast(Worksheet, self.workbook.create_sheet(self.input_sheet_title))
            sheet.cell(
                row=1, column=1, value="Inputs the calculations use that no other tab shows"
            ).font = Font(bold=True, size=12)
            for column, header in enumerate(("Input", "Value"), start=1):
                cell = sheet.cell(row=3, column=column, value=header)
                cell.font = Font(bold=True)
                cell.fill = _HEADER_FILL
            sheet.column_dimensions["A"].width = 60
            sheet.column_dimensions["B"].width = 22
            self._input_sheet = sheet
        return self._input_sheet

    def add_total_line(self, code: str, label: str, keys: tuple[str, ...] = ("value",)) -> None:
        """A calculated total beneath a tab whose section carries none.

        The figure is not a line of the return; it is the sum other tabs take from
        this one, labelled as calculated. Nothing sealed is restated.
        """
        table = self.table(code)
        if table is None or table.total_row is not None or not table.codes:
            return
        row = table.first_row + len(table.codes)
        for column in range(1, max(table.columns.values()) + 1):
            styled = table.sheet.cell(row=row, column=column)
            styled.font = Font(bold=True)
            styled.fill = _TOTAL_FILL
        label_column = table.columns.get("description", 1)
        table.sheet.cell(row=row, column=label_column, value=f"{label} (calculated)")
        for key in keys:
            formula = table.column(key)
            if formula is not None:
                cell = table.sheet.cell(row=row, column=table.columns[key], value=f"={formula}")
                cell.number_format = _GHS_FORMAT
        self.tables = {**self.tables, code: _with_total(table, row)}


def _with_total(table: Table, row: int) -> Table:
    return Table(table.sheet, table.columns, table.codes, table.first_row, row)


def _ratio(numerator: str, denominator: str) -> str:
    """A division that reads 0, never ``#DIV/0!``, when the denominator is empty."""
    return f"IF({denominator}=0,0,{numerator}/{denominator}*100)"


# --- Capital adequacy ---------------------------------------------------------------


def _capital(plan: _Plan) -> None:
    plan.add_total_line("at1", "Additional Tier 1 capital")
    plan.add_total_line("tier2", "Tier 2 capital")
    plan.add_total_line("credit_rwa", "Credit risk-weighted assets", ("balance", "value"))
    cet1 = plan.table("cet1")
    if cet1 is None:
        return
    plan.total(cet1, how="Sum of the CET1 components less the deductions")
    _weighted(plan, "credit_rwa", "Exposure × risk weight")
    _general_provisions(plan)
    _market(plan)
    _operational(plan)
    _capital_headline(plan, cet1)
    _capital_ratios(plan)


def _general_provisions(plan: _Plan) -> None:
    """General provisions enter Tier 2 up to a share of credit RWA."""
    tier2, credit = plan.table("tier2"), plan.table("credit_rwa")
    code = plan.recorded("general_provisions_line")
    if tier2 is None or credit is None or not isinstance(code, str) or tier2.row(code) is None:
        return
    booked = _decimal(plan.recorded("general_provisions_booked_ghs"))
    plan.put(
        tier2,
        "value",
        tier2.row(code),
        "MIN({booked},{credit}*{cap}/100)",
        "Booked general provisions, up to the cap on credit RWA",
        booked=plan.input(
            "general_provisions_booked_ghs",
            "General provisions booked (GHS '000)",
            None if booked is None else booked / _THOUSAND,
            _GHS_FORMAT,
        ),
        credit=credit.ref("value", credit.total_row),
        cap=plan.input(
            "tier2_gp_cap_pct_credit_rwa",
            "Cap on general provisions in Tier 2 (% of credit RWA)",
            plan.recorded("tier2_gp_cap_pct_credit_rwa"),
            _PCT_FORMAT,
        ),
    )


def _multiplier(plan: _Plan, table: Table, row: int, key: str, label: str) -> str | None:
    """The RWA multiplier as the return applied it (RWA ÷ capital charge)."""
    rwa = _decimal(table.sheet.cell(row=row, column=table.columns["value"]).value)
    charge = _decimal(table.sheet.cell(row=row, column=table.columns["balance"]).value)
    if rwa is None or not charge:
        return None
    return plan.input(key, label, (rwa / charge).quantize(Decimal("0.0001")), _NUMBER_FORMAT)


def _prescribed_share(plan: _Plan, table: Table, row: int) -> None:
    """RWA prescribed as a percentage of credit RWA (SDI, Act 930 s.29)."""
    credit = plan.table("credit_rwa")
    plan.put(
        table,
        "value",
        row,
        "{credit}*{rate_pct}/100",
        "Credit RWA × prescribed percentage",
        credit=None if credit is None else credit.ref("value", credit.total_row),
    )


def _market(plan: _Plan) -> None:
    table = plan.table("market_rwa")
    if table is None or len(table.codes) < 3:
        return
    rows = table.rows
    if len(rows) == 3:
        _prescribed_share(plan, table, rows[-1])
        return
    long_, short, charge, rwa = rows[0], rows[1], rows[-2], rows[-1]
    for row in (long_, short):
        plan.put(table, "value", row, "{balance}", "The position itself")
    plan.put(
        table,
        "balance",
        charge,
        "MAX({long},{short})",
        "Larger of the net long and net short positions",
        long=table.at("balance", long_),
        short=table.at("balance", short),
    )
    plan.put(table, "value", charge, "{balance}*{rate_pct}/100", "Open position × charge rate")
    plan.put(table, "balance", rwa, "{charge}", "The FX charge", charge=table.at("value", charge))
    plan.put(
        table,
        "value",
        rwa,
        "{balance}*{multiplier}",
        "FX charge × RWA multiplier",
        multiplier=_multiplier(
            plan, table, rwa, "market_multiplier", "Market risk: RWA multiplier on the charge"
        ),
    )


def _operational(plan: _Plan) -> None:
    table = plan.table("operational_rwa")
    if table is None or not table.codes:
        return
    rows = table.rows
    if len(rows) == 1:
        _prescribed_share(plan, table, rows[0])
        return
    years, charge, rwa = rows[:-2], rows[-2], rows[-1]
    for row in years:
        plan.put(table, "value", row, "{balance}", "Gross income for the year")
    if years:
        income = [str(table.at("value", row)) for row in years]
        plan.put(
            table,
            "balance",
            charge,
            "+".join(f"MAX({ref},0)" for ref in income),
            "Positive gross income in the window",
        )
        counted = "+".join(f"IF({ref}>0,1,0)" for ref in income)
        plan.put(
            table,
            "value",
            charge,
            f"IF(({counted})=0,0,{{balance}}*{{rate_pct}}/100/({counted}))",
            "Gross income × alpha ÷ years with positive income",
        )
    plan.put(table, "balance", rwa, "{charge}", "The BIA charge", charge=table.at("value", charge))
    plan.put(
        table,
        "value",
        rwa,
        "{balance}*{multiplier}",
        "BIA charge × RWA multiplier",
        multiplier=_multiplier(
            plan,
            table,
            rwa,
            "operational_multiplier",
            "Operational risk: RWA multiplier on the charge",
        ),
    )


def _last_value(table: Table | None) -> str:
    """The RWA a market or operational tab ends on; nothing filed counts as 0."""
    if table is None or not table.codes:
        return "0"
    return str(table.ref("value", table.rows[-1]))


def _total_value(table: Table | None) -> str:
    if table is None or table.total_row is None:
        return "0"
    return str(table.ref("value", table.total_row))


def _capital_headline(plan: _Plan, cet1: Table) -> None:
    headline = plan.table("headline_comparative")
    if headline is None:
        return
    for code, template, how in (
        ("cet1_total_ghs", _total_value(cet1), "Total of the CET1 tab"),
        (
            "tier1_total_ghs",
            "{cet1}+" + _total_value(plan.table("at1")),
            "CET1 + Additional Tier 1",
        ),
        (
            "total_capital_ghs",
            "{tier1}+" + _total_value(plan.table("tier2")),
            "Tier 1 + Tier 2",
        ),
        (
            "total_rwa_ghs",
            "+".join(
                (
                    _total_value(plan.table("credit_rwa")),
                    _last_value(plan.table("market_rwa")),
                    _last_value(plan.table("operational_rwa")),
                )
            ),
            "Credit + market + operational RWA",
        ),
    ):
        plan.put(
            headline,
            "value",
            headline.row(code),
            template,
            how,
            cet1=headline.at("value", headline.row("cet1_total_ghs")),
            tier1=headline.at("value", headline.row("tier1_total_ghs")),
        )


def _capital_ratios(plan: _Plan) -> None:
    ratios, headline = plan.table("capital_ratios"), plan.table("headline_comparative")
    if ratios is None or headline is None:
        return
    exposure = _decimal(plan.recorded("leverage_exposure_ghs"))
    for code, numerator, how in (
        ("12.1", "cet1_total_ghs", "CET1 ÷ total RWA × 100"),
        ("12.2", "tier1_total_ghs", "Tier 1 ÷ total RWA × 100"),
        ("12.3", "total_capital_ghs", "Total capital ÷ total RWA × 100"),
        ("12.4", "tier1_total_ghs", "Tier 1 ÷ leverage exposure × 100"),
    ):
        denominator = (
            headline.line("total_rwa_ghs")
            if code != "12.4"
            else plan.input(
                "leverage_exposure_ghs",
                "Leverage exposure measure (GHS '000)",
                None if exposure is None else exposure / _THOUSAND,
                _GHS_FORMAT,
            )
        )
        plan.put(
            ratios,
            "value",
            ratios.row(code),
            _ratio("{numerator}", "{denominator}"),
            how,
            numerator=headline.line(numerator),
            denominator=denominator,
        )
    plan.each(
        ratios,
        "passed",
        'IF({value}>={minimum_pct},"Yes","No")',
        "Ratio at or above the minimum",
    )


# --- Liquidity ----------------------------------------------------------------------


def _weighted(plan: _Plan, code: str, how: str = "Balance × rate") -> Table | None:
    table = plan.table(code)
    if table is not None:
        plan.each(table, "value", "{balance}*{rate_pct}/100", how)
    return table


def _lcr(plan: _Plan) -> None:
    hqla, summary = plan.table("hqla"), plan.table("lcr_summary")
    outflows = _weighted(plan, "outflows", "Balance × run-off rate")
    inflows = _weighted(plan, "inflows", "Balance × inflow rate")
    if hqla is None or summary is None or outflows is None or inflows is None:
        return
    plan.total(hqla)
    plan.total(outflows)
    gross = inflows.column("value") or "0"
    plan.put(
        inflows,
        "value",
        inflows.total_row,
        f"MIN({gross},{{outflows}}*{{cap}}/100)",
        "Sum of the inflows, up to the cap on outflows",
        outflows=outflows.ref("value", outflows.total_row),
        cap=plan.input(
            "lcr_inflow_cap_pct",
            "Cap on cash inflows (% of cash outflows)",
            plan.recorded("lcr_inflow_cap_pct"),
            _PCT_FORMAT,
        ),
    )
    for code, source, how in (
        ("3.0", hqla, "Total of the HQLA tab"),
        ("5.0", outflows, "Total of the outflows tab"),
        ("7.0", inflows, "Total of the inflows tab"),
    ):
        plan.put(summary, "value", summary.row(code), _total_ref(source), how)
    at = {code: summary.at("value", summary.row(code)) for code in ("3.0", "5.0", "7.0", "8.0")}
    plan.put(
        summary,
        "value",
        summary.row("8.0"),
        "{out}-{into}",
        "Outflows − inflows after the cap",
        out=at["5.0"],
        into=at["7.0"],
    )
    plan.put(
        summary,
        "value",
        summary.row("9.0"),
        _ratio("{hqla}", "{net}"),
        "HQLA ÷ net cash outflows × 100",
        hqla=at["3.0"],
        net=at["8.0"],
    )


def _total_ref(table: Table) -> str | None:
    return table.ref("value", table.total_row)


def _nsfr(plan: _Plan) -> None:
    asf, rsf = _weighted(plan, "nsfr_asf"), _weighted(plan, "nsfr_rsf")
    summary = plan.table("nsfr_summary")
    if asf is None or rsf is None or summary is None:
        return
    plan.total(asf)
    plan.total(rsf)
    plan.put(
        summary,
        "value",
        summary.row("14.0"),
        _ratio("{asf}", "{rsf}"),
        "Available ÷ required stable funding × 100",
        asf=_total_ref(asf),
        rsf=_total_ref(rsf),
    )


def _headline_links(plan: _Plan) -> None:
    """Headline figures that restate a line of another tab."""
    headline = plan.table("headline_comparative")
    if headline is None:
        return
    for code, section, line in (
        ("hqla_total_ghs", "lcr_summary", "3.0"),
        ("total_outflows_ghs", "lcr_summary", "5.0"),
        ("net_outflows_30d_ghs", "lcr_summary", "8.0"),
        ("lcr_pct", "lcr_summary", "9.0"),
        ("asf_total_ghs", "nsfr_asf", None),
        ("rsf_total_ghs", "nsfr_rsf", None),
        ("nsfr_pct", "nsfr_summary", "14.0"),
        ("npl_ratio_pct", "npl_levels", "npl_ratio_pct"),
        ("npl_stock_ghs", "npl_levels", "npl_stock_ghs"),
    ):
        source = plan.table(section)
        if source is None:
            continue
        ref = _total_ref(source) if line is None else source.line(line)
        plan.put(headline, "value", headline.row(code), ref, f"From the {source.sheet.title} tab")


# --- Liquidity monitoring tools (LMTD tables) ---------------------------------------

_PRUDENTIAL_RATIOS: Final = {
    "narrow_to_volatile": ("narrow", "volatile"),
    "broad_to_volatile": ("broad", "volatile"),
    "narrow_to_short_term": ("narrow", "short_term"),
    "broad_to_short_term": ("broad", "short_term"),
    "narrow_to_total_deposits": ("narrow", "total_deposits"),
    "broad_to_total_deposits": ("broad", "total_deposits"),
    "narrow_to_total_assets": ("narrow", "total_assets"),
    "broad_to_total_assets": ("broad", "total_assets"),
}


def _prudential_ratios(plan: _Plan) -> None:
    inputs, ratios = (
        plan.table("prudential_ratio_inputs"),
        plan.table("prudential_ratio_percentages"),
    )
    if inputs is None or ratios is None:
        return
    for code, (numerator, denominator) in _PRUDENTIAL_RATIOS.items():
        for key, source in (
            ("value", "value"),
            ("previous_month_pct", "previous_month_ghs"),
        ):
            plan.put(
                ratios,
                key,
                ratios.row(code),
                _ratio("{numerator}", "{denominator}"),
                "Liquid assets ÷ the base × 100",
                numerator=inputs.line(numerator, source),
                denominator=inputs.line(denominator, source),
            )
    plan.put(
        inputs,
        "value",
        inputs.total_row,
        "{narrow}",
        "The narrow liquid assets line",
        narrow=inputs.at("value", inputs.row("narrow")),
    )


_LADDER_SUMS: Final = {
    "1": (("2", "3", "4"), "+", "Items 2 to 4"),
    "5": (("6", "7", "8", "9"), "+", "Items 6 to 9"),
    "10": (("1", "5"), "-", "Item 1 less item 5"),
    "12": (("13", "14"), "+", "Items 13 and 14"),
    "14": (("15", "16", "17"), "+", "Items 15 to 17"),
}


def _maturity_ladder(plan: _Plan) -> None:
    table = plan.table("maturity_ladder")
    if table is None:
        return
    buckets = [key for key in table.columns if key.endswith("_ghs")]
    dated = [key for key in buckets if key != "non_contractual_ghs"]
    if not dated:
        return
    for code, (parts, sign, how) in _LADDER_SUMS.items():
        for key in buckets:
            refs = [table.at(key, table.row(part)) for part in parts]
            if None not in refs:
                plan.put(table, key, table.row(code), sign.join(map(str, refs)), how)
    cumulative = table.row("11")
    for index, key in enumerate(dated):
        previous = table.at(dated[index - 1], cumulative) if index else None
        here = table.at(key, table.row("10"))
        plan.put(
            table,
            key,
            cumulative,
            "{here}" if previous is None else "{previous}+{here}",
            "Running sum of item 10 across the dated buckets",
            here=here,
            previous=previous,
        )
    plan.put(
        table,
        "value",
        cumulative,
        "{last}",
        "The last dated bucket",
        last=table.at(dated[-1], cumulative),
    )
    _row_sums(plan, table, buckets, skip=cumulative)
    plan.put(
        table,
        "value",
        table.total_row,
        "{mismatch}",
        "Total of item 10",
        mismatch=table.at("value", table.row("10")),
    )


def _row_sums(plan: _Plan, table: Table, keys: list[str], *, skip: int | None = None) -> None:
    """Each line's total is the sum of its buckets, which sit side by side."""
    for row in table.rows:
        if row != skip and keys:
            plan.put(
                table,
                "value",
                row,
                f"SUM({table.at(keys[0], row)}:{table.at(keys[-1], row)})",
                "Sum of the buckets",
            )


def _simple_totals(plan: _Plan) -> None:
    for code in ("items_no_contractual_maturity", "collateral_rehypothecation"):
        table = plan.table(code)
        if table is not None:
            plan.total(table)
    collateral = plan.table("collateral_rehypothecation")
    if collateral is not None:
        plan.each(
            collateral,
            "value",
            "{total_amounts_ghs}-{hypothecated_ghs}",
            "Collateral received less already re-hypothecated",
        )


def _total_liabilities(plan: _Plan) -> str | None:
    ladder = plan.table("maturity_ladder")
    return None if ladder is None else ladder.line("5")


def _funding_concentration(plan: _Plan) -> None:
    table = plan.table("funding_concentration")
    if table is None:
        return
    total = table.row("total")
    names = [row for row in table.rows if total is not None and row < total]
    for row in names:
        plan.put(
            table,
            "pct_total_liabilities",
            row,
            _ratio("{value}", "{liabilities}"),
            "Funding ÷ total liabilities × 100",
            liabilities=_total_liabilities(plan),
        )
    plan.put(table, "value", total, table.column("value", names), "Sum of the counterparties")
    plan.put(
        table, "value", table.total_row, "{total}", "The total line", total=table.at("value", total)
    )
    inputs = plan.table("prudential_ratio_inputs")
    for share, amount in (
        ("top20_pct_of_deposits", "top20_total"),
        ("top100_pct_of_deposits", "top100_total"),
    ):
        plan.put(
            table,
            "value",
            table.row(share),
            _ratio("{amount}", "{deposits}"),
            "Their deposits ÷ total deposits × 100, before netting pledged deposits",
            amount=table.at("value", table.row(amount)),
            deposits=None if inputs is None else inputs.line("total_deposits"),
        )


def _currency_mismatch(plan: _Plan) -> None:
    table = plan.table("assets_liabilities_by_currency")
    if table is None:
        return
    plan.each(table, "value", "{assets_ghs}-{liabilities_ghs}", "Assets − liabilities")
    plan.each(
        table,
        "mismatch_pct_total_liabilities",
        _ratio("{value}", "{liabilities}"),
        "Mismatch ÷ total liabilities × 100",
        liabilities=_total_liabilities(plan),
    )
    plan.total(table)


def _bucket_grids(plan: _Plan) -> None:
    for code in ("maturity_of_exposures", "deposit_funding_concentration"):
        table = plan.table(code)
        if table is not None:
            _row_sums(plan, table, [key for key in table.columns if key.endswith("_ghs")])
    exposures = plan.table("maturity_of_exposures")
    if exposures is None:
        return
    buckets = [key for key in exposures.columns if key.endswith("_ghs")]
    for prefix, label in (
        ("B", "counterparties"),
        ("C_", "significant currencies (assets)"),
        ("D_", "significant currencies (liabilities)"),
    ):
        total = "B_total" if prefix == "B" else f"{prefix}total"
        members = [
            exposures.first_row + index
            for index, code in enumerate(exposures.codes)
            if code.startswith(prefix) and code != total
        ]
        for key in buckets:
            refs = [str(exposures.at(key, row)) for row in members]
            if refs:
                plan.put(
                    exposures,
                    key,
                    exposures.row(total),
                    f"SUM({','.join(refs)})",
                    f"Sum of the {label}",
                )


def _unencumbered(plan: _Plan) -> None:
    table = plan.table("unencumbered_assets")
    if table is None:
        return
    plan.each(
        table,
        "monetized_value_ghs",
        "{value}*(100-{haircut_pct})/100",
        "Value after the haircut",
    )
    totals: list[str] = []
    for block in ("A", "B"):
        total = table.row(f"{block}_total")
        if total is None:
            continue
        members = [row for row in table.rows if re.fullmatch(rf"{block}\d+", table.code_at(row))]
        plan.put(table, "value", total, table.column("value", members), "Sum of the assets above")
        totals.append(str(table.at("value", total)))
    plan.put(table, "value", table.total_row, "+".join(totals) or None, "Section A + section B")


def _collateral_received(plan: _Plan) -> None:
    table = plan.table("collateral_received")
    if table is None:
        return
    total = table.row("grand_total")
    rows = [row for row in table.rows if row != total]
    for key in ("value", "group_issued_ghs", "bog_eligible_ghs", "unavailable_ghs"):
        plan.put(table, key, total, table.column(key, rows), "Sum of the lines above")


def _lcr_by_currency(plan: _Plan) -> None:
    table = plan.table("lcr_by_currency")
    if table is None:
        return
    currencies = [key for key in table.columns if key.endswith("_ghs")]
    ratio = table.row("lcr_pct")
    _row_sums(plan, table, currencies, skip=ratio)
    for key in (*currencies, "value"):

        def at(code: str, key: str = key) -> str | None:
            return table.at(key, table.row(code))

        for code in ("stock_of_hqla", "total_adjusted_hqla"):
            plan.put(
                table,
                key,
                table.row(code),
                "{l1}+{l2a}+{l2b}",
                "Level 1 + Level 2A + Level 2B",
                l1=at("level_1"),
                l2a=at("level_2a"),
                l2b=at("level_2b"),
            )
        plan.put(
            table,
            key,
            table.row("net_cash_outflow"),
            "{out}-{into}",
            "Outflow − inflow",
            out=at("total_cash_outflow"),
            into=at("total_cash_inflow"),
        )
        plan.put(
            table,
            key,
            ratio,
            _ratio("{hqla}", "{net}"),
            "HQLA ÷ net cash outflow × 100",
            hqla=at("total_adjusted_hqla"),
            net=at("net_cash_outflow"),
        )


# --- Large exposures ----------------------------------------------------------------


def _large_exposures(plan: _Plan) -> None:
    nof = _decimal(plan.totals.get("nof_ghs"))
    for code in ("template_1", "template_2", "template_3", "template_4"):
        table = plan.table(code)
        if table is None:
            continue
        plan.each(table, "value", "{drawn_ghs}+{undrawn_ccf_ghs}", "Drawn + undrawn")
        if table.codes:
            plan.total(table)
        if "pct_nof" in table.columns:
            plan.each(
                table,
                "pct_nof",
                _ratio("{value}", "{nof}"),
                "Exposure ÷ Net Own Funds × 100",
                nof=plan.input(
                    "nof_ghs",
                    "Net Own Funds (GHS '000)",
                    None if nof is None else nof / _THOUSAND,
                    _GHS_FORMAT,
                ),
            )


# --- Interest rate and foreign exchange risk ----------------------------------------


def _interest_rate(plan: _Plan) -> None:
    gap, summary = plan.table("repricing_gap"), plan.table("summary")
    if gap is not None:
        plan.each(gap, "value", "{rsa_ghs}-{rsl_ghs}", "Rate-sensitive assets − liabilities")
        for row in gap.rows:
            first = row == gap.first_row
            plan.put(
                gap,
                "cumulative_gap_ghs",
                row,
                "{value}" if first else "{previous}+{value}",
                "Running sum of the gap",
                previous=None if first else gap.at("cumulative_gap_ghs", row - 1),
            )
    scenarios = plan.table("eve_scenarios")
    if scenarios is None or summary is None:
        return
    plan.each(
        scenarios,
        "value",
        "{eve_ghs}-{base}/1000",
        "EVE under the shock − base EVE",
        base=summary.line("eve_base_ghs"),
    )
    plan.each(
        scenarios,
        "delta_eve_pct_tier1",
        _ratio("{value}*1000", "{tier1}"),
        "Change in EVE ÷ Tier 1 × 100",
        tier1=summary.line("tier1_ghs"),
    )
    plan.each(
        scenarios,
        "breach",
        'IF(ABS({delta_eve_pct_tier1})>{limit},"Yes","No")',
        "Change larger than the limit",
        limit=plan.input(
            "eve_limit_pct",
            "Limit on the change in EVE (% of Tier 1)",
            plan.metadata.get("eve_limit_pct"),
            _PCT_FORMAT,
        ),
    )
    worst = str(plan.metadata.get("worst_scenario") or "")
    for code, key, scale in (
        ("worst_eve_change_ghs", "value", "*1000"),
        ("worst_eve_change_pct_tier1", "delta_eve_pct_tier1", ""),
    ):
        source = scenarios.line(worst, key)
        plan.put(
            summary,
            "value",
            summary.row(code),
            None if source is None else source + scale,
            "The worst scenario on the EVE tab",
        )


def _fx_limits(plan: _Plan) -> tuple[str | None, str | None]:
    single = plan.input(
        "nop_single_limit_pct",
        "Single-currency limit (% of capital base)",
        plan.metadata.get("nop_single_limit_pct"),
        _PCT_FORMAT,
    )
    aggregate = plan.input(
        "nop_aggregate_limit_pct",
        "Aggregate limit (% of capital base)",
        plan.metadata.get("nop_aggregate_limit_pct"),
        _PCT_FORMAT,
    )
    return single, aggregate


def _net_open_position(  # noqa: PLR0913 - the two returns differ only in these names
    plan: _Plan,
    positions_code: str,
    summary_code: str,
    base_line: str,
    pct_key: str,
    pct_line: str,
    unit: str,
) -> None:
    """FX-NOP and the daily return: the same arithmetic over their own tabs.

    ``unit`` converts a GHS '000 position into the summary tab's own unit.
    """
    positions, summary = plan.table(positions_code), plan.table(summary_code)
    if positions is None or summary is None:
        return
    single, aggregate = _fx_limits(plan)
    base = summary.line(base_line)
    plan.each(
        positions,
        pct_key,
        _ratio(f"ABS({{value}}){unit}", "{base}"),
        "Absolute position ÷ capital base × 100",
        base=base,
    )
    plan.each(
        positions,
        "within_single_limit",
        f'IF({{{pct_key}}}<={{limit}},"Yes","No")',
        "Within the single-currency limit",
        limit=single,
    )
    cells = [str(positions.ref("value", row)) for row in positions.rows]
    if not cells:
        return
    plan.put(
        summary,
        "value",
        summary.row("sum_long_ghs"),
        f"({'+'.join(f'MAX({cell},0)' for cell in cells)}){unit}",
        "Sum of the long positions",
    )
    plan.put(
        summary,
        "value",
        summary.row("sum_short_ghs"),
        f"({'+'.join(f'MAX(-{cell},0)' for cell in cells)}){unit}",
        "Sum of the short positions",
    )
    plan.put(
        summary,
        "value",
        summary.row("nop_ghs"),
        "MAX({long},{short})",
        "Larger of the long and short sums",
        long=summary.at("value", summary.row("sum_long_ghs")),
        short=summary.at("value", summary.row("sum_short_ghs")),
    )
    plan.put(
        summary,
        "value",
        summary.row(pct_line),
        _ratio("{nop}", "{own_base}"),
        "Aggregate position ÷ capital base × 100",
        nop=summary.at("value", summary.row("nop_ghs")),
        own_base=summary.at("value", summary.row(base_line)),
    )
    scenarios = plan.table("scenario_nop")
    if scenarios is not None:
        plan.each(
            scenarios,
            "nop_pct_tier1",
            _ratio(f"{{value}}{unit}", "{base}"),
            "Position under the shock ÷ capital base × 100",
            base=base,
        )
        plan.each(
            scenarios,
            "within_aggregate_limit",
            'IF({nop_pct_tier1}<={limit},"Yes","No")',
            "Within the aggregate limit",
            limit=aggregate,
        )


def _foreign_exchange(plan: _Plan) -> None:
    _net_open_position(
        plan,
        "currency_positions",
        "nop_summary",
        "tier1_ghs",
        "abs_pct_tier1",
        "nop_pct_tier1",
        "*1000",
    )
    _net_open_position(
        plan, "nop_by_currency", "nop_aggregate", "nof_ghs", "abs_pct_nof", "nop_pct_nof", ""
    )
    var = plan.table("standalone_var")
    positions = plan.table("currency_positions")
    if var is not None and positions is not None:
        for row in var.rows:
            plan.put(
                var,
                "net_ghs",
                row,
                positions.line(var.code_at(row)),
                "From the positions tab",
            )


# --- Asset quality ------------------------------------------------------------------


def _non_performing_loans(plan: _Plan) -> None:
    levels = plan.table("npl_levels")
    if levels is None:
        return

    def at(code: str) -> str | None:
        return levels.at("value", levels.row(code))

    npl = at("npl_stock_ghs")
    for code, template, how in (
        ("npl_ratio_pct", _ratio("{npl}", "{gross}"), "NPLs ÷ gross loans × 100"),
        (
            "net_npl_ratio_pct",
            _ratio("({npl}-{provisions})", "{gross}"),
            "(NPLs − specific provisions) ÷ gross loans × 100",
        ),
        (
            "npl_coverage_pct",
            _ratio("{provisions}", "{npl}"),
            "Specific provisions ÷ NPLs × 100",
        ),
    ):
        plan.put(
            levels,
            "value",
            levels.row(code),
            template,
            how,
            npl=npl,
            gross=at("total_gross_loans_ghs"),
            provisions=at("specific_provisions_ghs"),
        )
    for section, total, parts in (
        (
            "write_offs",
            "write_offs_total_ghs",
            ("write_offs_wilful_ghs", "write_offs_non_wilful_ghs"),
        ),
        (
            "recoveries",
            "recovery_total_ghs",
            ("recovery_property_ghs", "recovery_non_property_ghs", "recovery_unsecured_ghs"),
        ),
    ):
        table = plan.table(section)
        if table is None:
            continue
        refs = [table.at("value", table.row(part)) for part in parts]
        if None not in refs:
            plan.put(table, "value", table.row(total), "+".join(map(str, refs)), "Sum of the lines")
    write_offs = plan.table("write_offs")
    if write_offs is not None:
        plan.put(
            write_offs,
            "value",
            write_offs.row("write_offs_pct_of_npl"),
            _ratio("{total}", "{npl}"),
            "Write-offs ÷ NPLs × 100",
            total=write_offs.at("value", write_offs.row("write_offs_total_ghs")),
            npl=levels.line("npl_stock_ghs"),
        )
    plan.add_total_line("credit_migration", "Exposure across all movements")


# --- Stress testing -----------------------------------------------------------------


def _stress_positions(plan: _Plan) -> None:
    for code in ("t1_summary_positions", "t1_post_capitalisation"):
        table = plan.table(code)
        if table is None:
            continue
        plan.each(table, "value", "{tier1}+{tier2}", "Tier 1 + Tier 2")
        for key, numerator, how in (
            ("cet1_ratio_pct", "{cet1}", "CET1 ÷ total RWA × 100"),
            ("tier1_ratio_pct", "{tier1}", "Tier 1 ÷ total RWA × 100"),
            ("car_pct", "{value}", "Total capital ÷ total RWA × 100"),
        ):
            plan.each(table, key, _ratio(numerator, "{total_rwa}"), how)
    _capital_required(plan)
    losses = plan.table("t1_impact_of_adverse")
    if losses is not None:
        plan.add_total_line("t1_impact_of_adverse", "Loss across all years and classes")
    projection = plan.table("t2_capital_projection")
    if projection is not None:
        plan.each(
            projection,
            "cet1_after_deductions",
            "{gross_cet1}-{total_deductions}",
            "Gross CET1 − deductions",
        )
        plan.each(
            projection,
            "value",
            "{cet1_after_deductions}+{at1_eligible}+{tier2_eligible}",
            "CET1 after deductions + eligible AT1 + eligible Tier 2",
        )


def _car_target(plan: _Plan) -> str | None:
    return plan.input(
        "car_target_pct",
        "Capital adequacy ratio required (%)",
        plan.metadata.get("car_target_pct"),
        _PCT_FORMAT,
    )


def _capital_required(plan: _Plan) -> None:
    positions, required = plan.table("t1_summary_positions"), plan.table("t1_capital_required")
    if positions is None or required is None:
        return
    paid_up = plan.input(
        "paid_up_min",
        "Minimum paid-up capital (GHS '000)",
        plan.metadata.get("paid_up_min"),
        _NUMBER_FORMAT,
    )
    for row in required.rows:
        stressed = positions.row(f"stress_{required.code_at(row)}")
        plan.put(
            required,
            "value",
            row,
            "MAX({rwa}*{target}/100-{capital},0)",
            "RWA × required ratio less the capital held, if positive",
            rwa=positions.ref("total_rwa", stressed),
            target=_car_target(plan),
            capital=positions.ref("value", stressed),
        )
        plan.put(
            required,
            "paid_up_shortfall",
            row,
            "MAX({minimum}-{paid_up},0)",
            "Minimum paid-up capital less the amount held, if positive",
            minimum=paid_up,
            paid_up=positions.ref("paid_up", stressed),
        )


def _stress_statements(plan: _Plan) -> None:
    profit = plan.table("t3_profit_and_loss")
    if profit is not None:
        plan.each(
            profit,
            "profit_before_tax",
            "{net_interest_income}+{fees_and_commissions}-{operating_expenses}-{impairment_losses}",
            "Income less operating expenses and impairment",
        )
        plan.each(profit, "value", "{profit_before_tax}-{tax}", "Profit before tax − tax")
        plan.each(
            profit,
            "adjusted_retained_earnings_for_car",
            "{value}-{distributions}",
            "Profit after tax − distributions",
        )
    position = plan.table("t4_financial_position")
    if position is not None:
        plan.each(
            position,
            "value",
            "{loans}+{cash_and_balances}+{short_term_investments}+{other_assets}",
            "Sum of the asset lines",
        )
        plan.each(
            position, "total_liabilities", "{total_deposits}+{borrowings}", "Deposits + borrowings"
        )
    rwa = plan.table("t5_rwa")
    if rwa is not None:
        plan.each(
            rwa,
            "value",
            "{credit_rwa}+{operational_rwa}+{market_rwa}",
            "Credit + operational + market RWA",
        )
        plan.each(
            rwa,
            "pillar1_requirement",
            "{value}*{target}/100",
            "Total RWA × required ratio",
            target=_car_target(plan),
        )
        plan.each(
            rwa,
            "total_capital_requirement",
            "SUM({pillar1_requirement},{pillar2_total})",
            "Pillar 1 + Pillar 2",
        )
    pillar2 = plan.table("t5_pillar2")
    if pillar2 is not None:
        risks = [
            key
            for key in pillar2.columns
            if key.startswith("pillar2_") and key not in {"pillar2_total", "pillar2_coverage"}
        ]
        for row in pillar2.rows:
            # A risk with no recorded charge prints in words; SUM passes over it.
            plan.put(
                pillar2,
                "pillar2_total",
                row,
                f"SUM({pillar2.at(risks[0], row)}:{pillar2.at(risks[-1], row)})",
                "Sum of the recorded risks",
            )


def _management_actions(plan: _Plan) -> None:
    table = plan.table("t1_management_actions")
    if table is None:
        return
    plan.each(
        table,
        "value",
        "SUM({capital_raised_total},{revision_of_dividend_policy},"
        "{change_in_business_strategy},{sale_of_assets},{risk_reduction},{other})",
        "Sum of the actions",
    )


def _stress_pack(plan: _Plan) -> None:
    capital = plan.table("pro_forma_capital")
    if capital is not None:
        plan.each(
            capital,
            "end_car_pct",
            _ratio("{value}", "{total_rwa_ghs}"),
            "Total capital ÷ total RWA × 100",
        )
    attribution = plan.table("attribution")
    if attribution is not None:
        plan.each(attribution, "value", "{stressed_pct}-{baseline_pct}", "Stressed − baseline")


_RULES: Final[tuple[Callable[[_Plan], None], ...]] = (
    _capital,
    _lcr,
    _nsfr,
    _non_performing_loans,
    _headline_links,
    _prudential_ratios,
    _maturity_ladder,
    _simple_totals,
    _funding_concentration,
    _currency_mismatch,
    _bucket_grids,
    _unencumbered,
    _collateral_received,
    _lcr_by_currency,
    _large_exposures,
    _interest_rate,
    _foreign_exchange,
    _stress_positions,
    _management_actions,
    _stress_statements,
    _stress_pack,
)


# --- Proving and writing ------------------------------------------------------------


def _cells(workbook: Workbook) -> tuple[dict[_CellKey, str], dict[_CellKey, _CellValue]]:
    formulas: dict[_CellKey, str] = {}
    values: dict[_CellKey, _CellValue] = {}
    for sheet in cast("list[Worksheet]", workbook.worksheets):
        for row in sheet.iter_rows():
            for cell in row:
                value: object = cell.value
                if value is None:
                    continue
                key = (sheet.title, cell.coordinate)
                if cell.data_type == "f":
                    formulas[key] = str(value)
                elif isinstance(value, Decimal | int | float):
                    values[key] = float(value)
                else:
                    values[key] = str(value)
    return formulas, values


def _reproduces(formula: _Formula, result: _CellValue, sealed: _CellValue) -> bool:
    if isinstance(sealed, str) or isinstance(result, str):
        return result == sealed
    if result is None or sealed is None:
        return False
    column = formula.table.columns[formula.key]
    number_format = formula.table.sheet.cell(row=formula.row, column=column).number_format
    allowed = max(_TOLERANCE.get(number_format, 0.001), abs(sealed) * _RELATIVE_TOLERANCE)
    return abs(float(result) - float(sealed)) <= allowed


def _proven(
    plan: _Plan, formulas: Mapping[_CellKey, str], sealed: Mapping[_CellKey, _CellValue]
) -> dict[_CellKey, _Formula]:
    """The formulas that reproduce the sealed figures, first alone and then together."""

    figures = WorkbookEvaluator(formulas, sealed)

    def alone(formula: _Formula) -> _CellValue:
        own = formula.table.sheet.title
        return evaluate(formula.text, lambda cell: figures.value(cell.sheet or own, cell.ref))

    accepted = {
        key: formula
        for key, formula in plan.proposed.items()
        if _reproduces(formula, alone(formula), sealed.get(key))
    }
    while True:
        together = WorkbookEvaluator(
            {**formulas, **{key: formula.text for key, formula in accepted.items()}}, sealed
        )
        kept = {
            key: formula
            for key, formula in accepted.items()
            if _reproduces(formula, together.value(*key), sealed.get(key))
        }
        if len(kept) == len(accepted):
            return kept
        accepted = kept


def _qualified(formula: _Formula) -> str:
    """The formula as another tab would write it."""
    prefix = _quoted(formula.table.sheet.title) + "!"
    return "".join(
        f"{prefix}{text}" if kind in {"ref", "range"} and "!" not in text else text
        for kind, text in tokenize(formula.text)
    )


def _line_label(formula: _Formula) -> str:
    table = formula.table
    if formula.row not in table.rows:
        return "Total"
    column = table.columns.get("description")
    label = table.sheet.cell(row=formula.row, column=column).value if column else None
    return str(label or table.code_at(formula.row))


def _check_tab(
    sheet: Worksheet,
    plan: _Plan,
    accepted: Mapping[_CellKey, _Formula],
    sealed: Mapping[_CellKey, _CellValue],
    heading: tuple[str, str],
) -> None:
    kept = [key for key in plan.proposed if key not in accepted]
    sheet.cell(row=1, column=1, value=heading[0]).font = Font(bold=True, color="9C0006")
    sheet.cell(row=2, column=1, value="Formula Check").font = Font(bold=True, size=12)
    sheet.cell(row=3, column=1, value=heading[1]).font = Font(italic=True, size=9)
    summary = f"{len(accepted)} cells are live formulas that give the filed figure."
    if kept:
        summary += (
            f" {len(kept)} cells keep the filed figure as a number, because recalculating them "
            "from the tabs gives a different result; they read CHECK below."
        )
    sheet.cell(row=4, column=1, value=summary)
    headers = ("Tab", "Cell", "Line", "Calculation", "Recalculated", "Filed figure", "Check")
    for column, header in enumerate(headers, start=1):
        cell = sheet.cell(row=6, column=column, value=header)
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL
    row = 7
    for key in (*kept, *accepted):
        formula, filed = plan.proposed[key], sealed.get(key)
        if isinstance(filed, str) or filed is None:
            continue
        source = formula.table.sheet.cell(
            row=formula.row, column=formula.table.columns[formula.key]
        )
        recalculated = (
            str(formula.table.ref(formula.key, formula.row))
            if key in accepted
            else _qualified(formula)
        )
        texts = (key[0], key[1], _line_label(formula), formula.how)
        for column, text in enumerate(texts, start=1):
            sheet.cell(row=row, column=column, value=text).data_type = "s"
        sheet.cell(row=row, column=5, value=f"={recalculated}").number_format = source.number_format
        sheet.cell(row=row, column=6, value=filed).number_format = source.number_format
        allowed = max(
            _TOLERANCE.get(source.number_format, 0.001), abs(float(filed)) * _RELATIVE_TOLERANCE
        )
        sheet.cell(
            row=row, column=7, value=f'=IF(ABS(E{row}-F{row})<={allowed:.10f},"MATCH","CHECK")'
        )
        row += 1
    for column, width in enumerate((34, 8, 46, 52, 20, 20, 10), start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.freeze_panes = "A7"


def write_live_formulas(  # noqa: PLR0913 - one workbook, fully described
    workbook: Workbook,
    tables: Mapping[str, Table],
    snapshot: Mapping[str, object],
    *,
    heading: tuple[str, str],
    inputs_title: str,
    check_title: str,
) -> None:
    """Replace every sealed figure the workbook can recompute with its formula."""
    totals = cast("list[dict[str, object]]", snapshot.get("totals") or [])
    plan = _Plan(
        workbook,
        tables,
        _metadata(snapshot),
        {str(row.get("code")): row.get("value") for row in totals},
        inputs_title,
    )
    for rule in _RULES:
        rule(plan)
    formulas, sealed = _cells(workbook)
    accepted = _proven(plan, formulas, sealed)
    for formula in accepted.values():
        table = formula.table
        target = cast(Cell, table.sheet.cell(row=formula.row, column=table.columns[formula.key]))
        target.value = formula.text
    if plan.proposed:
        sheet = cast(Worksheet, workbook.create_sheet(check_title))
        _check_tab(sheet, plan, accepted, sealed, heading)


_FORMULA_CELL = re.compile(
    rb'<c r="(?P<ref>[A-Z]+\d+)"(?P<attrs>[^>]*)>(?P<f><f[^>]*>.*?</f>)<v\s*(?:/>|>[^<]*</v>)</c>',
    re.DOTALL,
)


def with_saved_results(payload: bytes) -> bytes:
    """The same workbook with each formula's result saved beside it.

    openpyxl writes a formula with no result, which Excel fills in on opening but a
    preview shows as an empty cell. A formula the evaluator cannot read is left for
    Excel to calculate.
    """
    workbook = load_workbook(io.BytesIO(payload))
    formulas, values = _cells(workbook)
    if not formulas:
        return payload
    engine = WorkbookEvaluator(formulas, values)
    parts = _sheet_parts(payload, workbook.sheetnames)
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(payload)) as source,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for name in source.namelist():
            data = source.read(name)
            title = parts.get(name)
            if title is not None:
                data = _FORMULA_CELL.sub(_result_writer(engine, title), data)
            target.writestr(name, data)
    return out.getvalue()


def _sheet_parts(payload: bytes, titles: Iterable[str]) -> dict[str, str]:
    """``xl/worksheets/sheetN.xml`` → tab title; openpyxl numbers them in tab order."""
    parts = {f"xl/worksheets/sheet{index}.xml": title for index, title in enumerate(titles, 1)}
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        missing = set(parts) - set(archive.namelist())
    if missing:
        msg = f"workbook parts not found: {sorted(missing)}"
        raise ValueError(msg)
    return parts


def _result_writer(engine: WorkbookEvaluator, title: str) -> Callable[[re.Match[bytes]], bytes]:
    def write(match: re.Match[bytes]) -> bytes:
        ref = match["ref"].decode()
        try:
            result = engine.value(title, ref)
        except UnsupportedFormulaError:
            return match[0]
        if result is None:
            return match[0]
        kind, text = b"", ""
        if isinstance(result, bool):
            kind, text = b' t="b"', "1" if result else "0"
        elif isinstance(result, str):
            kind, text = b' t="str"', escape(result)
        else:
            text = repr(float(result))
        return b"".join(
            (
                b'<c r="',
                match["ref"],
                b'"',
                match["attrs"],
                kind,
                b">",
                match["f"],
                b"<v>",
                text.encode(),
                b"</v></c>",
            )
        )

    return write


__all__ = [
    "Table",
    "with_saved_results",
    "write_live_formulas",
]
