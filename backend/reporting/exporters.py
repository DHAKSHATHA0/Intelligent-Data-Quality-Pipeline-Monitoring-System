"""PDF and CSV export renderers, spreadsheet injection defense, and safe report paths."""

from __future__ import annotations

import csv
import math
import re
import uuid
from io import BytesIO, StringIO
from pathlib import PurePosixPath
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from backend.ingestion.storage import validate_storage_key
from backend.reporting.report_templates import (
    REPORT_TEMPLATES,
    BuiltReport,
    ReportSection,
    ReportTable,
    redact_sensitive_text,
)
from backend.services.errors import ReportError

_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def validate_report_filename(raw_filename: str, *, expected_ext: str | None = None) -> str:
    """Validate and normalize a download/storage filename, blocking path traversal."""
    if not raw_filename or "\x00" in raw_filename or "\\" in raw_filename or "/" in raw_filename:
        raise ReportError("Invalid report filename.", "invalid_report_path")
    stripped = raw_filename.strip()
    if stripped in {"", ".", ".."} or ".." in stripped:
        raise ReportError("Invalid report filename.", "invalid_report_path")
    if any(ord(ch) < 32 for ch in stripped):
        raise ReportError("Report filename contains control characters.", "invalid_report_path")

    path_obj = PurePosixPath(stripped)
    ext = path_obj.suffix.lower()
    if expected_ext is not None:
        norm_expected = expected_ext if expected_ext.startswith(".") else f".{expected_ext}"
        if ext != norm_expected.lower():
            ext = norm_expected.lower()
    stem = _SAFE_SLUG_RE.sub("_", path_obj.stem or "report").strip("._-") or "report"
    return f"{stem[:80]}{ext}"


def generate_report_storage_key(
    owner_id: uuid.UUID,
    report_id: uuid.UUID,
    filename: str,
) -> str:
    """Build a unique relative POSIX storage key inside the non-public `reports/` prefix."""
    safe_name = validate_report_filename(filename)
    unique_tag = uuid.uuid4().hex[:10]
    key = f"reports/{owner_id}/{report_id}_{unique_tag}_{safe_name}"
    validate_storage_key(key)
    return key


def sanitize_csv_cell(value: Any) -> Any:
    """Preserve safe numeric/null/boolean values and neutralize spreadsheet formula injection."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        return value

    text = redact_sensitive_text(str(value)).replace("\x00", "")
    if not text:
        return ""

    trimmed = text.lstrip(" ")
    if text[0] in _FORMULA_PREFIXES or (trimmed and trimmed[0] in _FORMULA_PREFIXES):
        return f"'{text}"
    return text


def render_report_csv(report: BuiltReport) -> bytes:
    """Render a `BuiltReport` into UTF-8 CSV bytes with formula-injection protection."""
    buf = StringIO()
    writer = csv.writer(buf, lineterminator="\n")

    populated_tables: list[tuple[ReportSection, ReportTable]] = []
    for section in report.sections:
        for table in section.tables:
            if table.columns and table.rows:
                populated_tables.append((section, table))

    meta_headers = ["report_id", "report_type", "dataset_name", "generated_at", "section", "table"]

    if populated_tables:
        dynamic_cols: list[str] = []
        seen_cols: set[str] = set()
        for _sec, table in populated_tables:
            for col in table.columns:
                col_str = str(col)
                if col_str not in seen_cols:
                    seen_cols.add(col_str)
                    dynamic_cols.append(col_str)

        headers = [*meta_headers, *dynamic_cols]
        writer.writerow([sanitize_csv_cell(h) for h in headers])

        for sec, table in populated_tables:
            for row in table.rows:
                record = [
                    str(report.report_id),
                    report.report_type.value,
                    report.dataset_name or "",
                    report.generated_at.isoformat(),
                    sec.title,
                    table.title,
                    *[row.get(col) for col in dynamic_cols],
                ]
                writer.writerow([sanitize_csv_cell(cell) for cell in record])
        return buf.getvalue().encode("utf-8")

    # Fallback when report has no populated tables (empty datasets or missing runs)
    headers = [*meta_headers[:5], "metric", "value", "available", "note"]
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    wrote_row = False
    for sec in report.sections:
        note_text = sec.summary
        if sec.notes:
            note_text = f"{sec.summary} | {' ; '.join(sec.notes)}" if sec.summary else " ; ".join(sec.notes)
        if sec.metrics:
            for m_key, m_val in sec.metrics:
                writer.writerow(
                    [
                        sanitize_csv_cell(v)
                        for v in (
                            str(report.report_id),
                            report.report_type.value,
                            report.dataset_name or "",
                            report.generated_at.isoformat(),
                            sec.title,
                            m_key,
                            m_val,
                            sec.available,
                            note_text,
                        )
                    ]
                )
                wrote_row = True
        else:
            writer.writerow(
                [
                    sanitize_csv_cell(v)
                    for v in (
                        str(report.report_id),
                        report.report_type.value,
                        report.dataset_name or "",
                        report.generated_at.isoformat(),
                        sec.title,
                        "status",
                        "available" if sec.available else "no_data",
                        sec.available,
                        note_text,
                    )
                ]
            )
            wrote_row = True

    if not wrote_row:
        writer.writerow(
            [
                sanitize_csv_cell(v)
                for v in (
                    str(report.report_id),
                    report.report_type.value,
                    report.dataset_name or "",
                    report.generated_at.isoformat(),
                    "Report",
                    "status",
                    report.status.value,
                    False,
                    "No section records available.",
                )
            ]
        )

    return buf.getvalue().encode("utf-8")


class _NumberedCanvas(rl_canvas.Canvas):
    """Canvas that stamps a subtle footer and `Page X of Y` across every page."""

    def __init__(self, *args: Any, generated_label: str = "", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._saved_page_states: list[dict[str, Any]] = []
        self._generated_label = generated_label

    def showPage(self) -> None:  # noqa: N802
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_footer(num_pages)
            super().showPage()
        super().save()

    def _draw_footer(self, page_count: int) -> None:
        self.saveState()
        self.setStrokeColor(colors.HexColor("#D5DDD0"))
        self.setLineWidth(0.5)
        self.line(0.6 * inch, 0.55 * inch, letter[0] - 0.6 * inch, 0.55 * inch)
        self.setFont("Helvetica", 8)
        self.setFillColor(colors.HexColor("#4B5B4E"))
        self.drawString(0.6 * inch, 0.38 * inch, f"IDQ Platform Report · {self._generated_label}")
        self.drawRightString(
            letter[0] - 0.6 * inch,
            0.38 * inch,
            f"Page {self._pageNumber} of {page_count}",
        )
        self.restoreState()


def render_report_pdf(report: BuiltReport) -> bytes:
    """Render a formatted professional PDF document from a `BuiltReport`."""
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=letter,
        leftMargin=0.6 * inch,
        rightMargin=0.6 * inch,
        topMargin=0.65 * inch,
        bottomMargin=0.75 * inch,
        title=redact_sensitive_text(report.title),
        author=redact_sensitive_text(report.generated_by),
    )

    styles = getSampleStyleSheet()
    forest_dark = colors.HexColor("#234F32")
    sage_bg = colors.HexColor("#E7EFE4")
    ivory_alt = colors.HexColor("#F7F4EC")
    border_grey = colors.HexColor("#C7D3C5")

    title_style = ParagraphStyle(
        "IdqTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=17,
        leading=21,
        textColor=forest_dark,
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "IdqSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#4A5A4D"),
        spaceAfter=10,
    )
    h2_style = ParagraphStyle(
        "IdqSectionHeading",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=15,
        textColor=forest_dark,
        spaceBefore=12,
        spaceAfter=4,
    )
    body_style = ParagraphStyle(
        "IdqBody",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=12.5,
        textColor=colors.HexColor("#1F2921"),
        spaceAfter=6,
    )
    cell_style = ParagraphStyle(
        "IdqCell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=7.5,
        leading=9.5,
        textColor=colors.HexColor("#1F2921"),
        wordWrap="CJK",
    )
    cell_header_style = ParagraphStyle(
        "IdqCellHeader",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7.8,
        leading=10,
        textColor=colors.white,
    )

    story: list[Any] = []
    template = REPORT_TEMPLATES[report.report_type]
    story.append(Paragraph(xml_escape(redact_sensitive_text(report.title)), title_style))
    story.append(
        Paragraph(
            xml_escape(f"{template.display_name} — {template.description}"),
            subtitle_style,
        )
    )
    story.append(HRFlowable(width="100%", thickness=1.2, color=forest_dark, spaceAfter=8))

    # Metadata grid
    source_summary = ", ".join(
        f"{k}: {v}" for k, v in report.source_record_ids.items() if v is not None
    ) or "None"
    meta_rows = [
        ("Report ID", str(report.report_id), "Report Type", template.display_name),
        ("Dataset", report.dataset_name or "Platform / Pipeline", "Dataset ID", str(report.dataset_id) if report.dataset_id else "N/A"),
        ("Generated By", report.generated_by, "Generated At (UTC)", report.generated_at.strftime("%Y-%m-%d %H:%M:%S UTC")),
        ("Status", report.status.value.upper(), "Primary Export", report.export_format.value.upper()),
        ("Source Records", redact_sensitive_text(source_summary), "", ""),
    ]
    available_width = letter[0] - 1.2 * inch
    meta_table_data = []
    for k1, v1, k2, v2 in meta_rows:
        meta_table_data.append(
            [
                Paragraph(f"<b>{xml_escape(k1)}</b>", cell_style),
                Paragraph(xml_escape(redact_sensitive_text(v1)), cell_style),
                Paragraph(f"<b>{xml_escape(k2)}</b>", cell_style) if k2 else Paragraph("", cell_style),
                Paragraph(xml_escape(redact_sensitive_text(v2)), cell_style) if v2 else Paragraph("", cell_style),
            ]
        )
    meta_table = Table(
        meta_table_data,
        colWidths=[1.1 * inch, 2.55 * inch, 1.15 * inch, available_width - 4.8 * inch],
    )
    meta_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), ivory_alt),
                ("GRID", (0, 0), (-1, -1), 0.4, border_grey),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("SPAN", (1, 4), (3, 4)),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(meta_table)
    story.append(Spacer(1, 10))

    # Sections
    for sec in report.sections:
        status_tag = "Available" if sec.available else "No Data Recorded"
        story.append(Paragraph(xml_escape(f"{sec.title} [{status_tag}]"), h2_style))
        if sec.summary:
            story.append(Paragraph(xml_escape(redact_sensitive_text(sec.summary)), body_style))

        if sec.metrics:
            kv_rows: list[list[Any]] = []
            for idx in range(0, len(sec.metrics), 2):
                k1, v1 = sec.metrics[idx]
                if idx + 1 < len(sec.metrics):
                    k2, v2 = sec.metrics[idx + 1]
                else:
                    k2, v2 = "", ""
                kv_rows.append(
                    [
                        Paragraph(f"<b>{xml_escape(k1)}</b>", cell_style),
                        Paragraph(xml_escape(redact_sensitive_text(v1)), cell_style),
                        Paragraph(f"<b>{xml_escape(k2)}</b>", cell_style) if k2 else Paragraph("", cell_style),
                        Paragraph(xml_escape(redact_sensitive_text(v2)), cell_style) if k2 else Paragraph("", cell_style),
                    ]
                )
            kv_tbl = Table(
                kv_rows,
                colWidths=[1.35 * inch, 2.3 * inch, 1.35 * inch, available_width - 5.0 * inch],
            )
            kv_tbl.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, -1), sage_bg),
                        ("GRID", (0, 0), (-1, -1), 0.35, border_grey),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("TOPPADDING", (0, 0), (-1, -1), 3),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ]
                )
            )
            story.append(kv_tbl)
            story.append(Spacer(1, 6))

        for tbl in sec.tables:
            if not tbl.columns or not tbl.rows:
                continue
            story.append(Paragraph(f"<b>{xml_escape(tbl.title)}</b>", body_style))
            display_cols = list(tbl.columns[:8])
            col_w = available_width / max(1, len(display_cols))
            tbl_data: list[list[Any]] = [
                [Paragraph(xml_escape(c), cell_header_style) for c in display_cols]
            ]
            for row in tbl.rows[:60]:
                tbl_data.append(
                    [
                        Paragraph(xml_escape(_format_pdf_cell(row.get(c))), cell_style)
                        for c in display_cols
                    ]
                )
            pdf_tbl = Table(tbl_data, colWidths=[col_w] * len(display_cols), repeatRows=1)
            pdf_tbl.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), forest_dark),
                        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, ivory_alt]),
                        ("GRID", (0, 0), (-1, -1), 0.35, border_grey),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("TOPPADDING", (0, 0), (-1, -1), 3),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ]
                )
            )
            story.append(pdf_tbl)
            if tbl.truncated or len(tbl.columns) > 8 or len(tbl.rows) > 60:
                story.append(
                    Paragraph(
                        f"<i>Showing bounded preview ({min(len(tbl.rows), 60)} of {tbl.total_rows or len(tbl.rows)} rows). Download CSV for full table columns/rows.</i>",
                        subtitle_style,
                    )
                )
            story.append(Spacer(1, 6))

        for note in sec.notes:
            story.append(Paragraph(f"• {xml_escape(redact_sensitive_text(note))}", body_style))

    if report.limitations:
        story.append(Paragraph("Context & Limitations", h2_style))
        for item in report.limitations:
            story.append(Paragraph(f"• {xml_escape(redact_sensitive_text(item))}", body_style))

    gen_label = report.generated_at.strftime("%Y-%m-%d %H:%M UTC")
    doc.build(
        story,
        canvasmaker=lambda *args, **kwargs: _NumberedCanvas(
            *args, generated_label=gen_label, **kwargs
        ),
    )
    return buf.getvalue()


def _format_pdf_cell(value: Any) -> str:
    if value is None:
        return "—"
    text = redact_sensitive_text(str(value))
    if len(text) > 140:
        return text[:137] + "..."
    return text
