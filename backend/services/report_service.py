"""Service facade re-exporting Phase 11 reporting operations from `backend.reporting`."""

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

__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "ReportDetail",
    "ReportDownloadPayload",
    "ReportSummary",
    "delete_report",
    "download_report",
    "export_report",
    "generate_report",
    "get_report",
    "list_reports",
]
