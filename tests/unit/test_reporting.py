"""Unit tests for Phase 11 report templates, PDF/CSV exporters, injection safety, and path guards."""

from __future__ import annotations

import csv
import io
import math
import uuid
from datetime import datetime, timezone

import pytest

from backend.database.models import ReportFormat, ReportStatus, ReportType
from backend.reporting.exporters import (
    generate_report_storage_key,
    render_report_csv,
    render_report_pdf,
    sanitize_csv_cell,
    validate_report_filename,
)
from backend.reporting.report_templates import (
    REPORT_TEMPLATES,
    BuiltReport,
    ReportSection,
    ReportTable,
)
from backend.services.errors import ReportError


def _sample_report(
    *,
    sections: tuple[ReportSection, ...] | None = None,
    limitations: tuple[str, ...] = (),
) -> BuiltReport:
    return BuiltReport(
        report_id=uuid.uuid4(),
        report_type=ReportType.COMPREHENSIVE_DATASET,
        title="Sales Report (sk-secret1234567890abcd)",
        dataset_id=uuid.uuid4(),
        dataset_name="sales_data",
        generated_at=datetime(2026, 11, 27, 12, 30, tzinfo=timezone.utc),
        generated_by="analyst_alice",
        generated_by_id=uuid.uuid4(),
        status=ReportStatus.READY,
        export_format=ReportFormat.PDF,
        source_record_ids={"profiling_snapshot_id": str(uuid.uuid4())},
        sections=sections
        or (
            ReportSection(
                key="profiling",
                title="Dataset Profiling",
                available=True,
                summary="Profiled 100 rows across 4 columns.",
                metrics=(("Rows", "100"), ("Columns", "4")),
                tables=(
                    ReportTable(
                        title="Column Summary",
                        columns=("column_name", "missing_count", "mean_value", "notes"),
                        rows=(
                            {"column_name": "revenue", "missing_count": 0, "mean_value": -12.5, "notes": "=SUM(A1:A2)"},
                            {"column_name": "region", "missing_count": None, "mean_value": float("nan"), "notes": "North € café"},
                        ),
                    ),
                ),
                notes=("Token sk-abcdef1234567890 must be redacted",),
            ),
            ReportSection(
                key="data_quality",
                title="Data Quality Validation",
                available=False,
                summary="No data quality validation runs exist for the selected dataset/version.",
            ),
        ),
        limitations=limitations or ("Validation section has no persisted runs.",),
    )


def test_all_report_types_have_templates() -> None:
    assert set(REPORT_TEMPLATES) == set(ReportType)
    for rtype, tpl in REPORT_TEMPLATES.items():
        assert tpl.report_type == rtype
        assert tpl.display_name
        assert tpl.description


def test_built_report_serialization_redacts_secrets() -> None:
    report = _sample_report()
    payload = report.to_dict()
    assert "sk-secret1234567890abcd" not in payload["title"]
    assert "[REDACTED]" in payload["title"]

    sec0 = payload["sections"][0]
    assert "sk-abcdef1234567890" not in sec0["notes"][0]
    assert "[REDACTED]" in sec0["notes"][0]

    reconstructed = BuiltReport.from_dict(payload)
    assert reconstructed.report_id == report.report_id
    assert reconstructed.report_type == ReportType.COMPREHENSIVE_DATASET
    assert len(reconstructed.sections) == 2
    assert reconstructed.sections[1].available is False


def test_csv_formula_injection_nulls_types_and_utf8() -> None:
    # Neutralize dangerous spreadsheet formulas on strings
    for payload in ("=1+1", "+cmd|' /C calc'!A0", "-cmd|' /C calc'!A0", "@SUM(1,2)", "\t=1+1", "\r+2", "  =HYPERLINK()"):
        sanitized = sanitize_csv_cell(payload)
        assert isinstance(sanitized, str)
        assert sanitized.startswith("'")

    # Preserve native numeric/boolean/null representations safely
    assert sanitize_csv_cell(-42.5) == -42.5
    assert sanitize_csv_cell(100) == 100
    assert sanitize_csv_cell(True) is True
    assert sanitize_csv_cell(None) == ""
    assert sanitize_csv_cell(float("nan")) == ""
    assert sanitize_csv_cell(float("inf")) == ""

    report = _sample_report()
    csv_bytes = render_report_csv(report)
    decoded = csv_bytes.decode("utf-8")
    rows = list(csv.DictReader(io.StringIO(decoded)))
    assert len(rows) == 2
    assert rows[0]["column_name"] == "revenue"
    assert rows[0]["mean_value"] == "-12.5"
    assert rows[0]["notes"] == "'=SUM(A1:A2)"
    assert rows[1]["missing_count"] == ""
    assert rows[1]["mean_value"] == ""
    assert rows[1]["notes"] == "North € café"
    assert "sk-secret1234567890abcd" not in decoded


def test_csv_empty_and_missing_sections_fallback() -> None:
    empty_report = _sample_report(
        sections=(
            ReportSection(
                key="profiling",
                title="Dataset Profiling",
                available=False,
                summary="No profiling snapshot exists.",
                notes=("Dataset has 0 runs.",),
            ),
        )
    )
    csv_bytes = render_report_csv(empty_report)
    rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
    assert len(rows) == 1
    assert rows[0]["available"] == "False"
    assert "No profiling snapshot exists" in rows[0]["note"]


def test_pdf_generation_valid_layout_and_wrapping() -> None:
    long_text = "word_" * 120
    report = _sample_report(
        sections=(
            ReportSection(
                key="anomalies",
                title="Anomaly Detection",
                available=True,
                summary="Detected outliers with long explanation text.",
                metrics=(("Total Anomalies", "1"), ("Severity", "high")),
                tables=(
                    ReportTable(
                        title="Findings",
                        columns=("column", "method", "explanation"),
                        rows=tuple(
                            {"column": f"col_{idx}", "method": "zscore", "explanation": long_text}
                            for idx in range(65)
                        ),
                        truncated=True,
                        total_rows=120,
                    ),
                ),
            ),
            ReportSection(
                key="cleaning",
                title="Data Cleaning",
                available=False,
                summary="No cleaning runs have been executed.",
            ),
        )
    )
    pdf_bytes = render_report_pdf(report)
    assert pdf_bytes.startswith(b"%PDF-")
    assert b"%%EOF" in pdf_bytes[-128:]
    assert len(pdf_bytes) > 1500
    assert b"sk-secret1234567890abcd" not in pdf_bytes


def test_report_filename_and_storage_key_path_traversal_guard() -> None:
    for bad in ("", "..", ".", "../secret.pdf", "dir/report.pdf", "dir\\report.csv", "bad\x00name.pdf", "bad\nname.pdf"):
        with pytest.raises(ReportError):
            validate_report_filename(bad)

    clean = validate_report_filename("Q4 Sales Report!!.csv", expected_ext="csv")
    assert clean == "Q4_Sales_Report.csv"

    key = generate_report_storage_key(uuid.uuid4(), uuid.uuid4(), clean)
    assert key.startswith("reports/")
    assert key.endswith("_Q4_Sales_Report.csv")
