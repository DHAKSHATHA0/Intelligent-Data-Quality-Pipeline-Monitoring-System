"""Transaction-owning reporting service: generation, history, export, download, and RBAC."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings, get_settings
from backend.database.models import (
    Dataset,
    Report,
    ReportFormat,
    ReportStatus,
    ReportType,
    StorageBackend,
    User,
)
from backend.ingestion.storage import DatasetStorage, get_storage, resolve_storage_backend
from backend.reporting.exporters import (
    generate_report_storage_key,
    render_report_csv,
    render_report_pdf,
    validate_report_filename,
)
from backend.reporting.report_builder import build_report
from backend.reporting.report_templates import (
    REPORT_TEMPLATES,
    BuiltReport,
    ReportSection,
    redact_sensitive_text,
    sanitize_payload,
)
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset
from backend.services.errors import PermissionDenied, ReportError, StorageError

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 30
_FORMAT_MIME: dict[ReportFormat, str] = {
    ReportFormat.PDF: "application/pdf",
    ReportFormat.CSV: "text/csv; charset=utf-8",
}


@dataclass(frozen=True)
class ReportSummary:
    """Detached metadata summary for a persisted report."""

    id: uuid.UUID
    owner_id: uuid.UUID
    owner_username: str
    dataset_id: uuid.UUID | None
    dataset_name: str | None
    title: str
    report_type: ReportType
    status: ReportStatus
    export_format: ReportFormat
    storage_backend: StorageBackend
    storage_key: str
    file_size_bytes: int
    source_refs: dict[str, Any]
    error_message: str | None
    expires_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class ReportDetail:
    """Detached report summary plus structured sections and limitations for preview."""

    summary: ReportSummary
    sections: tuple[ReportSection, ...]
    limitations: tuple[str, ...]


@dataclass(frozen=True)
class ReportDownloadPayload:
    """Binary payload returned on verified download or export."""

    report_id: uuid.UUID
    filename: str
    content_type: str
    export_format: ReportFormat
    data: bytes


def generate_report(
    session: Session,
    actor: AuthenticatedUser,
    *,
    report_type: ReportType | str,
    dataset_id: uuid.UUID | None = None,
    export_format: ReportFormat | str = ReportFormat.PDF,
    version_id: uuid.UUID | None = None,
    snapshot_id: uuid.UUID | None = None,
    validation_run_id: uuid.UUID | None = None,
    cleaning_run_id: uuid.UUID | None = None,
    analytics_run_id: uuid.UUID | None = None,
    anomaly_run_id: uuid.UUID | None = None,
    pipeline_run_id: uuid.UUID | None = None,
    title: str | None = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    storage: DatasetStorage | None = None,
    settings: Settings | None = None,
) -> ReportDetail:
    """Generate a verified PDF/CSV report, persist its artifact safely, and save metadata."""
    _require_active_actor(actor)
    resolved_type = _parse_report_type(report_type)
    resolved_format = _parse_report_format(export_format)
    if retention_days < 1 or retention_days > 3650:
        raise ReportError("Retention days must be between 1 and 3650.", "invalid_retention")

    cfg = settings or get_settings()
    active_storage = storage or get_storage(cfg)
    report_id = uuid.uuid4()

    built = build_report(
        session,
        actor,
        report_id=report_id,
        report_type=resolved_type,
        export_format=resolved_format,
        dataset_id=dataset_id,
        version_id=version_id,
        snapshot_id=snapshot_id,
        validation_run_id=validation_run_id,
        cleaning_run_id=cleaning_run_id,
        analytics_run_id=analytics_run_id,
        anomaly_run_id=anomaly_run_id,
        pipeline_run_id=pipeline_run_id,
        title=title,
    )

    payload_bytes = _render_bytes(built, resolved_format)
    if not payload_bytes:
        raise ReportError("Generated report payload was empty.", "render_failed")

    safe_filename = _safe_download_filename(built.title, report_id, resolved_format)
    storage_key = generate_report_storage_key(actor.id, report_id, safe_filename)
    active_storage.put_bytes(storage_key, payload_bytes)

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=int(retention_days))
    summary_payload = built.to_dict()
    refs_payload = sanitize_payload(built.source_record_ids)

    row = Report(
        id=report_id,
        owner_id=actor.id,
        dataset_id=built.dataset_id,
        title=built.title,
        report_type=resolved_type,
        status=ReportStatus.READY,
        export_format=resolved_format,
        storage_backend=active_storage.backend_type,
        storage_key=storage_key,
        source_refs_json=refs_payload,
        summary_json=summary_payload,
        file_size_bytes=len(payload_bytes),
        error_message=None,
        expires_at=expires_at,
    )

    try:
        session.add(row)
        session.commit()
        session.refresh(row)
    except Exception:
        session.rollback()
        try:
            active_storage.delete(storage_key)
        except StorageError:
            logger.warning("Failed to clean up report artifact %s after DB rollback.", storage_key)
        raise

    logger.info(
        "report_generated report_id=%s owner_id=%s type=%s format=%s dataset_id=%s bytes=%s",
        row.id,
        actor.id,
        resolved_type.value,
        resolved_format.value,
        row.dataset_id,
        row.file_size_bytes,
    )
    summary = _to_summary(row, owner_username=actor.username, dataset_name=built.dataset_name)
    return ReportDetail(summary=summary, sections=built.sections, limitations=built.limitations)


def list_reports(
    session: Session,
    actor: AuthenticatedUser,
    *,
    dataset_id: uuid.UUID | None = None,
    report_type: ReportType | str | None = None,
    limit: int = 50,
) -> list[ReportSummary]:
    """List reports strictly owned by `actor` (rechecking dataset read RBAC on each dataset report)."""
    if not actor.is_active:
        return []
    if dataset_id is not None and not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    clamped = max(1, min(limit, 200))
    stmt = (
        select(Report, User.username, Dataset.name)
        .join(User, User.id == Report.owner_id)
        .outerjoin(Dataset, Dataset.id == Report.dataset_id)
        .where(Report.owner_id == actor.id)
        .order_by(Report.created_at.desc(), Report.id.desc())
        .limit(clamped)
    )
    if dataset_id is not None:
        stmt = stmt.where(Report.dataset_id == dataset_id)
    if report_type is not None:
        stmt = stmt.where(Report.report_type == _parse_report_type(report_type))

    rows = session.execute(stmt).all()
    results: list[ReportSummary] = []
    for row, owner_username, ds_name in rows:
        if row.dataset_id is not None and not user_can_read_dataset(session, actor, row.dataset_id):
            continue
        results.append(_to_summary(row, owner_username=owner_username, dataset_name=ds_name))
    return results


def get_report(
    session: Session,
    actor: AuthenticatedUser,
    report_id: uuid.UUID,
) -> ReportDetail:
    """Retrieve a persisted report owned by `actor` after revalidating dataset access."""
    row, owner_username, ds_name = _get_authorized_report_row(
        session, actor, report_id, recheck_dataset=True
    )
    built = _built_from_row(row, owner_username=owner_username, dataset_name=ds_name)
    return ReportDetail(
        summary=_to_summary(row, owner_username=owner_username, dataset_name=ds_name),
        sections=built.sections,
        limitations=built.limitations,
    )


def export_report(
    session: Session,
    actor: AuthenticatedUser,
    report_id: uuid.UUID,
    *,
    export_format: ReportFormat | str = ReportFormat.PDF,
    storage: DatasetStorage | None = None,
) -> ReportDownloadPayload:
    """Export an authorized report in PDF or CSV format after rechecking RBAC and ownership."""
    target_format = _parse_report_format(export_format)
    row, owner_username, ds_name = _get_authorized_report_row(
        session, actor, report_id, recheck_dataset=True
    )
    _ensure_not_failed_or_expired(row)

    if target_format == row.export_format:
        active_storage = _resolve_report_storage(row, storage)
        if active_storage.exists(row.storage_key):
            data = active_storage.get_bytes(row.storage_key)
            return ReportDownloadPayload(
                report_id=row.id,
                filename=_safe_download_filename(row.title, row.id, target_format),
                content_type=_FORMAT_MIME[target_format],
                export_format=target_format,
                data=data,
            )

    built = _built_from_row(row, owner_username=owner_username, dataset_name=ds_name)
    data = _render_bytes(built, target_format)
    return ReportDownloadPayload(
        report_id=row.id,
        filename=_safe_download_filename(row.title, row.id, target_format),
        content_type=_FORMAT_MIME[target_format],
        export_format=target_format,
        data=data,
    )


def download_report(
    session: Session,
    actor: AuthenticatedUser,
    report_id: uuid.UUID,
    *,
    storage: DatasetStorage | None = None,
) -> ReportDownloadPayload:
    """Download the stored artifact bytes for an authorized report."""
    row, _owner_username, _ds_name = _get_authorized_report_row(
        session, actor, report_id, recheck_dataset=True
    )
    _ensure_not_failed_or_expired(row)

    active_storage = _resolve_report_storage(row, storage)
    data = active_storage.get_bytes(row.storage_key)
    return ReportDownloadPayload(
        report_id=row.id,
        filename=_safe_download_filename(row.title, row.id, row.export_format),
        content_type=_FORMAT_MIME[row.export_format],
        export_format=row.export_format,
        data=data,
    )


def delete_report(
    session: Session,
    actor: AuthenticatedUser,
    report_id: uuid.UUID,
    *,
    storage: DatasetStorage | None = None,
) -> None:
    """Delete a persisted report owned by `actor` and remove its stored artifact."""
    row, _owner_username, _ds_name = _get_authorized_report_row(
        session, actor, report_id, recheck_dataset=False
    )
    active_storage: DatasetStorage | None = None
    if row.storage_key:
        try:
            active_storage = _resolve_report_storage(row, storage)
        except StorageError:
            active_storage = None

    key_to_remove = row.storage_key
    session.delete(row)
    session.commit()

    if active_storage is not None and key_to_remove:
        try:
            active_storage.delete(key_to_remove)
        except StorageError:
            logger.warning("Could not delete report artifact key=%s after DB removal.", key_to_remove)


def _get_authorized_report_row(
    session: Session,
    actor: AuthenticatedUser,
    report_id: uuid.UUID,
    *,
    recheck_dataset: bool,
) -> tuple[Report, str, str | None]:
    _require_active_actor(actor)
    result = session.execute(
        select(Report, User.username, Dataset.name)
        .join(User, User.id == Report.owner_id)
        .outerjoin(Dataset, Dataset.id == Report.dataset_id)
        .where(Report.id == report_id, Report.owner_id == actor.id)
    ).one_or_none()
    if result is None:
        raise PermissionDenied("Report not found or access denied.")

    row, owner_username, ds_name = result
    if recheck_dataset and row.dataset_id is not None:
        if not user_can_read_dataset(session, actor, row.dataset_id):
            raise PermissionDenied("Dataset access is no longer permitted for this report.")
    return row, owner_username, ds_name


def _ensure_not_failed_or_expired(row: Report) -> None:
    if row.status == ReportStatus.FAILED:
        raise ReportError("This report failed generation and cannot be exported.", "report_failed")
    if row.status == ReportStatus.EXPIRED:
        raise ReportError("This report has expired.", "report_expired")
    if row.expires_at is not None and row.expires_at < datetime.now(timezone.utc):
        raise ReportError("This report has expired.", "report_expired")


def _built_from_row(row: Report, *, owner_username: str, dataset_name: str | None) -> BuiltReport:
    if isinstance(row.summary_json, dict) and "sections" in row.summary_json:
        return BuiltReport.from_dict(row.summary_json)
    return BuiltReport(
        report_id=row.id,
        report_type=row.report_type,
        title=row.title,
        dataset_id=row.dataset_id,
        dataset_name=dataset_name or REPORT_TEMPLATES[row.report_type].display_name,
        generated_at=row.created_at,
        generated_by=owner_username,
        generated_by_id=row.owner_id,
        status=row.status,
        export_format=row.export_format,
        source_record_ids=dict(row.source_refs_json or {}),
        sections=(),
        limitations=("Detailed report sections are unavailable for this record.",),
    )


def _render_bytes(built: BuiltReport, fmt: ReportFormat) -> bytes:
    if fmt == ReportFormat.PDF:
        return render_report_pdf(built)
    if fmt == ReportFormat.CSV:
        return render_report_csv(built)
    raise ReportError(f"Unsupported export format '{fmt.value}'.", "unsupported_format")


def _resolve_report_storage(row: Report, override: DatasetStorage | None) -> DatasetStorage:
    return resolve_storage_backend(row.storage_backend, override=override)


def _safe_download_filename(title: str, report_id: uuid.UUID, fmt: ReportFormat) -> str:
    slug_base = redact_sensitive_text(title or "idq_report").replace(" ", "_")
    candidate = f"{slug_base[:60]}_{str(report_id)[:8]}.{fmt.value}"
    return validate_report_filename(candidate, expected_ext=fmt.value)


def _parse_report_type(value: ReportType | str) -> ReportType:
    if isinstance(value, ReportType):
        return value
    try:
        return ReportType(str(value).strip().lower())
    except ValueError as exc:
        raise ReportError(f"Unsupported report type '{value}'.", "invalid_report_type") from exc


def _parse_report_format(value: ReportFormat | str) -> ReportFormat:
    if isinstance(value, ReportFormat):
        return value
    try:
        return ReportFormat(str(value).strip().lower())
    except ValueError as exc:
        raise ReportError(f"Unsupported export format '{value}'.", "invalid_report_format") from exc


def _require_active_actor(actor: AuthenticatedUser) -> None:
    if not actor.is_active:
        raise PermissionDenied("Active account is required.")


def _to_summary(row: Report, *, owner_username: str, dataset_name: str | None) -> ReportSummary:
    summary_dict = row.summary_json if isinstance(row.summary_json, dict) else {}
    resolved_ds_name = dataset_name or summary_dict.get("dataset_name")
    return ReportSummary(
        id=row.id,
        owner_id=row.owner_id,
        owner_username=owner_username,
        dataset_id=row.dataset_id,
        dataset_name=resolved_ds_name,
        title=row.title,
        report_type=row.report_type,
        status=row.status,
        export_format=row.export_format,
        storage_backend=row.storage_backend,
        storage_key=row.storage_key,
        file_size_bytes=int(row.file_size_bytes),
        source_refs=dict(row.source_refs_json or {}),
        error_message=row.error_message,
        expires_at=row.expires_at,
        created_at=row.created_at,
    )
