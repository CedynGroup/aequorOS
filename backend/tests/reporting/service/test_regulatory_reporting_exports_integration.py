"""Export engine tests: real packages via the backbone, all three kinds,
storage via the in-memory client (same monkeypatch seam as the market-data
adapter tests)."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from fastapi import HTTPException
from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import TenantContext
from app.liquidity.schemas.regulatory_liquidity import RegulatoryRunCreate
from app.liquidity.service import regulatory_liquidity
from app.models import (
    Bank,
    BankReportingPeriod,
    RegulatoryArtifactVersion,
    RegulatoryPackage,
    RegulatoryPackageArtifact,
)
from app.reporting.schemas.packages import RegulatoryPackageCreate
from app.reporting.service import generation
from app.reporting.service import workflow as reporting_workflow
from app.reporting.service.exports import export_package
from app.reporting.service.registry import REGISTRY, get_definition
from app.reporting.service.templates import (
    CURRENCY_UNIT_DIVISOR,
    CURRENCY_UNIT_NOTE,
    get_template,
)
from app.storage.public import DocumentBinding, DocumentFamily, find_sealed_document
from tests.fixtures.canonical_bank_fixture import (
    DEMO_ORG_ID,
    DEMO_USER_ID,
    SAMPLE_BANK_ID,
    materialize_canonical_test_book,
)
from tests.support.factories.canonical import seed_canonical_fixture
from tests.support.inmemory_storage import InMemoryStorageClient
from tests.support.sealed_documents import published_bytes

pytestmark = pytest.mark.usefixtures("return_generation_authority")

MAKER = TenantContext(
    organization_id=DEMO_ORG_ID, actor_user_id=DEMO_USER_ID, authorization_version=1
)
REPORTING_DATE = date(2026, 3, 31)


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> InMemoryStorageClient:
    client = InMemoryStorageClient()
    monkeypatch.setattr("app.reporting.service.exports.get_storage_client", lambda: client)
    return client


def _seed_with_baseline_run(db: Session) -> None:
    materialize_canonical_test_book(db)
    period_id = db.scalar(
        select(BankReportingPeriod.id).where(
            BankReportingPeriod.organization_id == DEMO_ORG_ID,
            BankReportingPeriod.bank_id == SAMPLE_BANK_ID,
            BankReportingPeriod.period_end == REPORTING_DATE,
        )
    )
    assert period_id is not None
    run = regulatory_liquidity.create_liquidity_run(
        db,
        MAKER,
        SAMPLE_BANK_ID,
        RegulatoryRunCreate(
            module="liquidity", reporting_period_id=period_id, scenario_code="baseline"
        ),
    )
    assert run.status == "succeeded"


def _generate(db: Session, return_code: str = "LCR-NSFR") -> RegulatoryPackage:
    read = generation.generate_package(
        db,
        MAKER,
        SAMPLE_BANK_ID,
        RegulatoryPackageCreate(return_code=return_code, reporting_date=REPORTING_DATE),
    )
    row = db.scalar(select(RegulatoryPackage).where(RegulatoryPackage.id == read.id))
    assert row is not None
    return row


def _generate_sdi_lmt(db: Session) -> tuple[RegulatoryPackage, Bank]:
    bank = Bank(
        organization_id=DEMO_ORG_ID,
        name="Formula Working Copy SDI",
        short_name="Formula SDI",
        currency="GHS",
        jurisdiction_code="GH",
        license_type="savings_and_loans",
        institution_type="savings_and_loans",
    )
    db.add(bank)
    db.flush()
    seed_canonical_fixture(
        db,
        organization_id=DEMO_ORG_ID,
        bank_id=bank.id,
        as_of=REPORTING_DATE,
    )
    db.add(
        BankReportingPeriod(
            organization_id=DEMO_ORG_ID,
            bank_id=bank.id,
            period_start=date(REPORTING_DATE.year, REPORTING_DATE.month, 1),
            period_end=REPORTING_DATE,
            label=REPORTING_DATE.strftime("%Y-%m"),
            status="closed",
        )
    )
    db.flush()
    read = generation.generate_package(
        db,
        MAKER,
        bank.id,
        RegulatoryPackageCreate(return_code="SDI-LMT-MONTHLY", reporting_date=REPORTING_DATE),
    )
    package = db.scalar(select(RegulatoryPackage).where(RegulatoryPackage.id == read.id))
    assert package is not None
    return package, bank


def _artifact_count(db: Session, package_id: UUID) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(RegulatoryPackageArtifact)
            .where(RegulatoryPackageArtifact.package_id == package_id)
        )
        or 0
    )


def _read_output(db: Session, storage: InMemoryStorageClient, object_path: str) -> bytes:
    slug = db.scalar(select(Bank.storage_slug).where(Bank.id == SAMPLE_BANK_ID))
    assert slug, "export_package assigns the bank storage slug on first use"
    return published_bytes(db, storage, slug=slug, context_path=object_path)


def test_export_all_kinds_upserts_artifacts_with_stable_checksums(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    _seed_with_baseline_run(db_session)
    package = _generate(db_session)

    artifacts = {
        kind: export_package(db_session, MAKER, package, kind) for kind in ("xlsx", "csv", "pdf")
    }
    db_session.commit()

    assert _artifact_count(db_session, package.id) == 3
    prefix = f"bog_returns/{REPORTING_DATE.isoformat()}/{package.id}/LCR-NSFR"
    assert artifacts["xlsx"].object_path == f"{prefix}.xlsx"
    # BSD3 is multi-section, so the csv-kind artifact is a zip container.
    assert artifacts["csv"].object_path == f"{prefix}.zip"
    assert artifacts["pdf"].object_path == f"{prefix}.pdf"
    for kind, artifact in artifacts.items():
        assert artifact.kind == kind
        assert artifact.size_bytes > 0
        assert len(artifact.checksum_sha256) == 64
        stored = _read_output(db_session, storage, artifact.object_path)
        assert len(stored) == artifact.size_bytes

    first_checksums = {kind: artifact.checksum_sha256 for kind, artifact in artifacts.items()}
    first_ids = {kind: artifact.id for kind, artifact in artifacts.items()}

    # Re-export replaces in place: same rows, same checksums, no duplicates.
    for kind in ("xlsx", "csv", "pdf"):
        again = export_package(db_session, MAKER, package, kind)
        assert again.id == first_ids[kind]
        assert again.checksum_sha256 == first_checksums[kind]
    db_session.commit()
    assert _artifact_count(db_session, package.id) == 3


def test_every_export_binds_its_archived_version_to_the_catalogue(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    """The export is a publication: one identity, one catalogue row, one binding.

    Before slice 2 the exporter wrote the document path and recorded whatever
    provider version came back, so "the artifact as filed" moved whenever the
    path was written again. The version row now names a catalogue identity whose
    key cannot be overwritten.
    """
    _seed_with_baseline_run(db_session)
    package = _generate(db_session)
    artifact = export_package(db_session, MAKER, package, "pdf")
    db_session.commit()

    [version] = db_session.scalars(
        select(RegulatoryArtifactVersion).where(RegulatoryArtifactVersion.package_id == package.id)
    )
    assert version.object_path == artifact.object_path
    assert version.checksum_sha256 == artifact.checksum_sha256

    document = find_sealed_document(
        db_session,
        version.organization_id,
        package.bank_id,
        DocumentBinding(DocumentFamily.ARTIFACT, version.id),
    )
    assert document is not None, "an exported revision is bound to its published identity"
    assert document.sha256 == version.checksum_sha256
    assert document.byte_length == version.size_bytes
    assert document.context_path == artifact.object_path
    assert document.physical_key.startswith("sealed/v1/")


def test_xlsx_round_trip_metadata_headers_and_totals(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    _seed_with_baseline_run(db_session)
    package = _generate(db_session)
    artifact = export_package(db_session, MAKER, package, "xlsx")
    payload = _read_output(db_session, storage, artifact.object_path)
    workbook = load_workbook(io.BytesIO(payload))

    metadata = workbook["Return Metadata"]
    pairs = {
        row[0].value: row[1].value
        for row in metadata.iter_rows(min_col=1, max_col=2)
        if row[0].value is not None
    }
    assert pairs["Institution"] == "Sample Bank Ltd"
    assert pairs["Reporting date"] == REPORTING_DATE.isoformat()
    assert pairs["Currency unit"] == CURRENCY_UNIT_NOTE
    assert pairs["Template fidelity"] == "PARTIAL"
    assert pairs["Package version"] == str(package.version)
    assert "solo" in str(pairs["Reporting basis"]).lower()

    template = get_template("bog-bsd3-liquidity-v1")
    assert template is not None
    hqla_layout = template.sections[0]
    assert hqla_layout.section_code == "hqla"
    sheet = workbook["Stock of HQLA"]
    headers = [sheet.cell(row=5, column=idx).value for idx in range(1, 4)]
    assert headers == [column.header for column in hqla_layout.columns]

    snapshot_sections = {s["code"]: s for s in package.snapshot["sections"]}
    hqla = snapshot_sections["hqla"]
    expected_total = Decimal(hqla["total"]["value"]) / CURRENCY_UNIT_DIVISOR
    total_row_idx = 5 + len(hqla["rows"]) + 1
    total_cell = sheet.cell(row=total_row_idx, column=3)
    assert Decimal(str(total_cell.value)) == expected_total
    assert total_cell.font.bold
    assert total_cell.number_format == "#,##0;(#,##0)"

    # Provenance footer sheet carries the source runs and input hashes.
    provenance = workbook["Fidelity & Provenance"]
    # BoG LCR Directive, 2026 (referenced, LMTD ¶4; unpublished) [confirm].
    assert package.snapshot["provenance"]["instrument_status"] == "unpublished"
    text = "\n".join(
        str(cell.value) for row in provenance.iter_rows() for cell in row if cell.value
    )
    assert f"package {package.id}" in text
    assert "Unpublished instrument; Basel reference; no filing obligation" in text
    assert package.source_runs[0]["input_hash"] in text
    assert package.source_runs[0]["engine_version"] in text


def test_xlsx_export_bytes_are_deterministic(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    _seed_with_baseline_run(db_session)
    package = _generate(db_session)
    first = export_package(db_session, MAKER, package, "xlsx").checksum_sha256
    second = export_package(db_session, MAKER, package, "xlsx").checksum_sha256
    assert first == second


def test_a_word_working_copy_is_refused_rather_than_rendered_as_a_pdf(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    """``docx_working`` is a real artifact kind on the wire (model, DB CHECK and
    export route) before any return renders one, so the exporter must refuse it
    BY NAME. The kind dispatch ends in a PDF fallback, so a missing branch would
    render a PDF, store it under a Word kind and report success."""
    _ = storage
    _seed_with_baseline_run(db_session)
    package = _generate(db_session)
    with pytest.raises(HTTPException) as excinfo:
        export_package(db_session, MAKER, package, "docx_working")
    assert excinfo.value.status_code == 409
    assert "export_kind_not_supported_for_return" in str(excinfo.value.detail)
    assert "Word working copy" in str(excinfo.value.detail)


def test_sdi_working_xlsx_contains_live_formula_calculations(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    package, bank = _generate_sdi_lmt(db_session)

    artifact = export_package(db_session, MAKER, package, "xlsx_working")
    assert bank.storage_slug is not None
    payload = published_bytes(
        db_session, storage, slug=bank.storage_slug, context_path=artifact.object_path
    )
    workbook = load_workbook(io.BytesIO(payload), data_only=False)

    assert artifact.kind == "xlsx_working"
    assert artifact.object_path.endswith("SDI-LMT-MONTHLY.working.xlsx")
    # The calculations sit in the return's own tabs; the Formula Check tab
    # carries the banner and recalculates each formula against the filed figure.
    assert "Working Calculations" not in workbook.sheetnames
    calculations = workbook["Formula Check"]
    banner = str(calculations["A1"].value)
    assert "FORMULA WORKBOOK" in banner
    # The SDI sheet's banner has to be TRUE. Since 2026-11-23 it is filed with
    # the return, so the claim it makes about itself is asserted here against the
    # behaviour that decides it: a label and a filing rule drifting apart is
    # exactly what went wrong before.
    assert "filed with the return" in banner
    definition = get_definition("SDI-LMT-MONTHLY")
    assert definition is not None
    assert reporting_workflow.filing_admits_artifact(
        "xlsx_working", generator=definition.generator
    ), "the banner says it is filed; the filing rule must agree"
    report_formulas = [
        cell
        for sheet in workbook.worksheets
        if sheet.title not in {"Formula Check", "Inputs"}
        for row in sheet.iter_rows()
        for cell in row
        if cell.data_type == "f"
    ]
    assert report_formulas, "the return's own tabs carry formulas"
    saved = load_workbook(io.BytesIO(payload), data_only=True)
    verdicts = [
        row[6]
        for row in saved["Formula Check"].iter_rows(values_only=True)
        if len(row) > 6 and row[6] in {"MATCH", "CHECK"}
    ]
    assert verdicts and set(verdicts) == {"MATCH"}


def test_pdf_export_is_valid_and_nonempty(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    _seed_with_baseline_run(db_session)
    package = _generate(db_session)
    artifact = export_package(db_session, MAKER, package, "pdf")
    payload = _read_output(db_session, storage, artifact.object_path)
    assert payload.startswith(b"%PDF")
    assert len(payload) == artifact.size_bytes
    assert artifact.size_bytes > 1000


def test_csv_zip_parses_with_metadata_sections_and_provenance(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    _seed_with_baseline_run(db_session)
    package = _generate(db_session)
    artifact = export_package(db_session, MAKER, package, "csv")
    payload = _read_output(db_session, storage, artifact.object_path)

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = archive.namelist()
        assert "00_metadata.csv" in names
        assert "01_hqla.csv" in names
        assert "99_provenance.csv" in names
        # One numbered file per template section (BSD3's 7 schedules + the
        # headline-comparative section) + metadata + provenance.
        assert len(names) == 10

        metadata_rows = archive.read("00_metadata.csv").decode("utf-8").splitlines()
        assert any("Sample Bank Ltd" in row for row in metadata_rows)
        assert any(CURRENCY_UNIT_NOTE in row for row in metadata_rows)

        hqla_rows = archive.read("01_hqla.csv").decode("utf-8").splitlines()
        assert hqla_rows[0] == "#section,hqla"
        header_idx = next(i for i, row in enumerate(hqla_rows) if row.startswith("Row,"))
        assert hqla_rows[header_idx] == "Row,Item,Amount (GHS '000)"
        snapshot_sections = {s["code"]: s for s in package.snapshot["sections"]}
        expected_total = (
            Decimal(snapshot_sections["hqla"]["total"]["value"]) / CURRENCY_UNIT_DIVISOR
        )
        total_cells = hqla_rows[-1].split(",")
        assert Decimal(total_cells[-1]) == expected_total

        provenance_rows = archive.read("99_provenance.csv").decode("utf-8").splitlines()
        assert any(package.source_runs[0]["input_hash"] in row for row in provenance_rows)


def test_missing_snapshot_section_raises_409(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    _ = storage
    _seed_with_baseline_run(db_session)
    package = _generate(db_session)
    snapshot = dict(package.snapshot)
    snapshot["sections"] = [
        section for section in snapshot["sections"] if section["code"] != "hqla"
    ]
    package.snapshot = snapshot
    # The seal is dropped on purpose: an edited snapshot would otherwise fail
    # the G3 integrity check first (covered in test_attestation_phase0.py), and
    # this case is about a snapshot that lacks a section the template requires.
    package.snapshot_sha256 = None
    db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        export_package(db_session, MAKER, package, "xlsx")
    assert exc_info.value.status_code == 409
    assert "snapshot_section_missing" in str(exc_info.value.detail)
    assert "hqla" in str(exc_info.value.detail)

    package.snapshot = {}
    db_session.commit()
    with pytest.raises(HTTPException) as empty_info:
        export_package(db_session, MAKER, package, "pdf")
    assert empty_info.value.status_code == 409
    assert "snapshot_empty" in str(empty_info.value.detail)


def test_headline_comparative_column_renders_prior_period(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    materialize_canonical_test_book(db_session)
    february = date(2026, 2, 28)
    for period_end in (february, REPORTING_DATE):
        period_id = db_session.scalar(
            select(BankReportingPeriod.id).where(
                BankReportingPeriod.organization_id == DEMO_ORG_ID,
                BankReportingPeriod.bank_id == SAMPLE_BANK_ID,
                BankReportingPeriod.period_end == period_end,
            )
        )
        assert period_id is not None
        run = regulatory_liquidity.create_liquidity_run(
            db_session,
            MAKER,
            SAMPLE_BANK_ID,
            RegulatoryRunCreate(
                module="liquidity", reporting_period_id=period_id, scenario_code="baseline"
            ),
        )
        assert run.status == "succeeded"
        generation.generate_package(
            db_session,
            MAKER,
            SAMPLE_BANK_ID,
            RegulatoryPackageCreate(return_code="LCR-NSFR", reporting_date=period_end),
        )

    package = db_session.scalar(
        select(RegulatoryPackage).where(
            RegulatoryPackage.return_code == "LCR-NSFR",
            RegulatoryPackage.reporting_date == REPORTING_DATE,
            RegulatoryPackage.status != "superseded",
        )
    )
    assert package is not None
    artifact = export_package(db_session, MAKER, package, "xlsx")
    payload = _read_output(db_session, storage, artifact.object_path)
    workbook = load_workbook(io.BytesIO(payload))
    sheet_name = next(name for name in workbook.sheetnames if name.startswith("Headline Totals"))
    sheet = workbook[sheet_name]
    headers = [sheet.cell(row=5, column=idx).value for idx in range(1, 5)]
    assert headers == ["Row", "Item", "Reporting Period", "Previous Period"]
    # The Previous-Period column (4) is populated for the March return.
    values = [sheet.cell(row=r, column=4).value for r in range(6, 6 + 7)]
    assert any(value not in (None, "") for value in values)


def test_lmt_return_exports_lcr_subset_and_data_backed_tools(
    db_session: Session, storage: InMemoryStorageClient
) -> None:
    _seed_with_baseline_run(db_session)
    package = _generate(db_session, return_code="LMT")
    assert package.snapshot["template_id"] == "bog-lmt-liquidity-v1"
    assert package.snapshot["fidelity"] == "PARTIAL"

    artifact = export_package(db_session, MAKER, package, "xlsx")
    payload = _read_output(db_session, storage, artifact.object_path)
    workbook = load_workbook(io.BytesIO(payload))
    # Metadata + the four LCR-subset sections + provenance. The NSFR sheets
    # stay absent, and with no canonical position data seeded here every
    # position-derived tool — including Table 9, canonical-based as of
    # P2-6 — is honestly absent (plan W6.3: tool sections render only when
    # their underlying data exists).
    assert workbook.sheetnames == [
        "Return Metadata",
        "Stock of HQLA",
        "Cash Outflows (30 days)",
        "Cash Inflows (30 days)",
        "Liquidity Coverage Ratio Summar",
        "Fidelity & Provenance",
    ]
    assert artifact.object_path.endswith("/LMT.xlsx")


def test_every_registry_entry_has_a_template_with_matching_sections() -> None:
    generator_sections = {
        "liquidity": {
            "hqla",
            "outflows",
            "inflows",
            "lcr_summary",
            "nsfr_asf",
            "nsfr_rsf",
            "nsfr_summary",
            "headline_comparative",
        },
        "capital": {
            "cet1",
            "at1",
            "tier2",
            "credit_rwa",
            "market_rwa",
            "operational_rwa",
            "capital_ratios",
            "headline_comparative",
        },
        "irrbb": {"repricing_gap", "eve_scenarios", "earnings_at_risk", "summary"},
        "fx": {
            "currency_positions",
            "standalone_var",
            "hedges",
            "scenario_nop",
            "nop_summary",
        },
        # W6 remainder: the DBK daily family reconstructs NOP + contingents
        # from the FX engine's baseline run (gap G5).
        "dbk": {"nop_by_currency", "nop_aggregate", "contingents"},
        "icaap_stress": {
            "forecast_summary",
            "forecast_path",
            "stress_summary",
            # ICAAP P0: the latest reverse-stress run, when one exists.
            "reverse_stress",
        },
        # Phase 5: the ICAAP submission IS the BoG Appendix II Tables 1–6, carried
        # from a Board-attested enterprise-stress run (docs/stress.md §1.8, §3.8).
        "icaap_stress_appendix2": {
            "t1_summary_positions",
            "t1_impact_of_adverse",
            "t1_capital_required",
            "t1_management_actions",
            "t1_post_capitalisation",
            "t1_residual",
            "t2_capital_projection",
            "t3_profit_and_loss",
            "t4_financial_position",
            "t5_rwa",
            # ICAAP P0: Table 5's per-risk Pillar 2 rows and the Board-attested
            # narrative (rendered as prose in the PDF).
            "t5_pillar2",
            "t6_risk_drivers",
            "governance",
            "stress_narrative",
        },
        # Phase 2 items 12/14: real obligations, unpublished forms — zero
        # sections until the official layouts land.
        "template_pending": set(),
        # Phase 2 item 6: the Board/ALCO stress pack re-tabulates stored runs.
        "stress_pack": {
            "traffic_lights",
            "ratio_evolution",
            "pro_forma_capital",
            "attribution",
            "reverse_stress_frontier",
            "recommended_actions",
        },
        # W6: the LMT return = the liquidity LCR subset + three canonical-data
        # monitoring tools; LE-MONTHLY = the five Large Exposures templates.
        "lmt": {
            "hqla",
            "outflows",
            "inflows",
            "lcr_summary",
            "prudential_ratio_inputs",
            "prudential_ratio_percentages",
            "maturity_ladder",
            "items_no_contractual_maturity",
            "collateral_rehypothecation",
            "collateral_received",
            "assets_liabilities_by_currency",
            "lcr_by_currency",
            "maturity_of_exposures",
            "deposit_funding_concentration",
            "funding_concentration",
            "unencumbered_assets",
        },
        "large_exposures": {
            "template_1",
            "template_1a",
            "template_2",
            "template_3",
            "template_4",
        },
        "sdi_lmt": {
            "prudential_ratio_inputs",
            "prudential_ratio_percentages",
            "liquidity_reserves",
            "maturity_ladder",
            "items_no_contractual_maturity",
            "collateral_rehypothecation",
            "funding_concentration",
            "assets_liabilities_by_currency",
            "maturity_of_exposures",
            "deposit_funding_concentration",
            "unencumbered_assets",
            "collateral_received",
        },
        "sdi_large_exposures": {
            "template_1",
            "template_1a",
            "template_2",
            "template_3",
            "template_4",
        },
        "sdi_stress_annual": {
            "t1_summary_positions",
            "t1_impact_of_adverse",
            "t1_capital_required",
            "t1_management_actions",
            "t1_post_capitalisation",
            "t1_residual",
            "t3_profit_and_loss",
            "t4_financial_position",
            "t5_rwa",
            "t5_pillar2",
            "t6_risk_drivers",
            "governance",
            "stress_narrative",
        },
        "sdi_irrbb": {
            "repricing_gap",
            "eve_scenarios",
            "earnings_at_risk",
            "summary",
        },
        # LRT corporate packs (plan W5) — event-driven master-data packs.
        "lrt_profile": {
            "general_details",
            "business_activities",
            "exchange_membership",
            "ownership",
            "licenses",
            "name_history",
        },
        "lrt_outlet": {"outlets_open", "outlets_closed", "required_documents"},
        "lrt_party": {
            "shareholders",
            "directors",
            "key_management",
            "auditors",
            "ubos",
            "outsourced",
            "liquidators",
            "due_diligence_checklist",
        },
        "lrt_capital": {"shareholder_register", "capital_summary", "capital_checklist"},
        # ICAAP P3: the filing family. Its templates declare NO section layouts
        # because an ICAAP report is a narrative document rendered by its own
        # renderer (``exports/icaap_pdf.py``), reached before the tabular
        # resolver runs. An empty set is the honest pairing: the template
        # references no generator section, so it cannot reference one that does
        # not exist. See templates.py's ICAAP block for the full reasoning.
        "icaap_report": set(),
        "icaap_disclosure": set(),
        "lrt_product": {"products", "product_checklist"},
        # Credit PR-6: the Notice 2025/23 monthly NPL report. Only npl_levels
        # and headline_comparative are unconditional; migration needs a prior
        # month-end book and the three event tables need ingested loan events -
        # the template marks those sections optional.
        "npl_monthly": {
            "npl_levels",
            "credit_migration",
            "write_offs",
            "recoveries",
            "restructuring",
            "headline_comparative",
        },
    }
    # Official BoG BSD forms: the bog_form generator emits exactly one section
    # per official sheet (sheet_<name>), which is what its templates reference —
    # derived from the catalogue so the two can never drift.
    from app.reporting.service.bog_forms.catalog import (  # noqa: PLC0415
        all_form_specs,
    )
    from app.reporting.service.bog_forms.registry_entries import (  # noqa: PLC0415
        _section_code,
    )

    generator_sections["bog_form"] = {
        _section_code(sheet.name) for spec in all_form_specs() for sheet in spec.sheets
    }
    for definition in REGISTRY.values():
        template = get_template(definition.template_id)
        assert template is not None, definition.template_id
        assert template.return_code == definition.code
        assert template.fidelity in ("CONFIRMED", "PARTIAL", "REPRESENTATIVE")
        assert template.source_citation
        section_codes = {layout.section_code for layout in template.sections}
        # Every layout must map to a section the generator actually emits —
        # templates never reference (or fabricate) data that does not exist.
        assert section_codes <= generator_sections[definition.generator]
        for layout in template.sections:
            assert layout.fidelity in ("CONFIRMED", "PARTIAL", "REPRESENTATIVE")
            assert layout.source_citation
            if layout.fidelity == "REPRESENTATIVE":
                assert layout.layout_id.endswith("_representative")
