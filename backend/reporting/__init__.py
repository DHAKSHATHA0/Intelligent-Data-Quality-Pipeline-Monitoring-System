"""Phase 11 reporting module: builders, templates, PDF/CSV exporters, and persistence service."""

from backend.reporting.exporters import (
    generate_report_storage_key,
    render_report_csv,
    render_report_pdf,
    sanitize_csv_cell,
    validate_report_filename,
)
from backend.reporting.report_builder import build_report
from backend.reporting.report_service import (
    DEFAULT_RETENTION_DAYS,
    ReportDetail,
    ReportDownloadPayload,
    ReportSummary,
    delete_report,
    download_report,
    export_report,
    generate_report,
    get_report,
    list_reports,
)
from backend.reporting.report_templates import (
    REPORT_TEMPLATES,
    BuiltReport,
    ReportSection,
    ReportTable,
    ReportTemplate,
    get_template,
)

__all__ = [
    "BuiltReport",
    "DEFAULT_RETENTION_DAYS",
    "REPORT_TEMPLATES",
    "ReportDetail",
    "ReportDownloadPayload",
    "ReportSection",
    "ReportSummary",
    "ReportTable",
    "ReportTemplate",
    "build_report",
    "delete_report",
    "download_report",
    "export_report",
    "generate_report",
    "generate_report_storage_key",
    "get_report",
    "get_template",
    "list_reports",
    "render_report_csv",
    "render_report_pdf",
    "sanitize_csv_cell",
    "validate_report_filename",
]
