"""Application service for versioned data cleaning, approval, and audit history."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.cleaning.operations import OperationSpec
from backend.cleaning.pipeline import (
    CleaningExecutionError,
    CleaningPipeline,
    CleaningPreviewResult,
    OperationReport,
)
from backend.cleaning.serializer import serialize_dataframe
from backend.database.models import (
    CleaningOperation,
    CleaningRun,
    Dataset,
    DatasetColumn,
    DatasetStatus,
    DatasetVersion,
    RunStatus,
    StorageBackend,
    VersionKind,
)
from backend.ingestion.readers import _infer_column_type, load_dataframe_from_bytes
from backend.ingestion.storage import DatasetStorage, generate_storage_key, resolve_storage_backend
from backend.ingestion.validators import sanitize_filename
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset, user_can_write_dataset
from backend.services.errors import CleaningError, PermissionDenied, StorageError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CleaningOperationInfo:
    id: uuid.UUID
    sequence: int
    operation_type: str
    config_json: dict[str, Any]
    rows_affected: int | None
    status: RunStatus


@dataclass(frozen=True)
class CleaningRunSummary:
    id: uuid.UUID
    dataset_id: uuid.UUID
    source_version_id: uuid.UUID
    source_version_number: int
    output_version_id: uuid.UUID | None
    output_version_number: int | None
    pipeline_run_id: uuid.UUID | None
    status: RunStatus
    approved: bool
    config_json: dict[str, Any]
    rows_in: int | None
    rows_out: int | None
    rows_removed: int | None
    rows_modified: int | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class CleaningRunDetail:
    summary: CleaningRunSummary
    operations: tuple[CleaningOperationInfo, ...]


def preview_cleaning(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    operations: list[OperationSpec],
    *,
    source_version_id: uuid.UUID | None = None,
    storage: DatasetStorage | None = None,
) -> CleaningPreviewResult:
    """Simulate a cleaning pipeline on a source version without persisting changes."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission to clean it.")

    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have write permission to clean it.")

    source_version = _resolve_version(session, dataset.id, version_id=source_version_id)
    active_storage = _resolve_storage(dataset, storage)
    raw_bytes = active_storage.get_bytes(source_version.storage_key)
    cfg = source_version.config_json or {}
    df, _ = load_dataframe_from_bytes(
        dataset.file_format,
        raw_bytes,
        sheet_name=cfg.get("selected_sheet"),
        encoding=cfg.get("encoding"),
    )
    return CleaningPipeline().preview(df, operations)


def apply_cleaning(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    operations: list[OperationSpec],
    *,
    approved: bool,
    source_version_id: uuid.UUID | None = None,
    pipeline_run_id: uuid.UUID | None = None,
    storage: DatasetStorage | None = None,
) -> CleaningRunDetail:
    """Execute an approved cleaning pipeline and create a new cleaned dataset version."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission to clean it.")
    if not approved:
        raise CleaningError(
            "Explicit user confirmation is required before applying cleaning transformations.",
            "approval_required",
        )

    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have write permission to clean it.")

    source_version = _resolve_version(session, dataset.id, version_id=source_version_id)
    active_storage = _resolve_storage(dataset, storage)
    raw_bytes = active_storage.get_bytes(source_version.storage_key)
    source_cfg = source_version.config_json or {}
    df, _ = load_dataframe_from_bytes(
        dataset.file_format,
        raw_bytes,
        sheet_name=source_cfg.get("selected_sheet"),
        encoding=source_cfg.get("encoding"),
    )

    started_at = datetime.now(timezone.utc)
    try:
        exec_result = CleaningPipeline().execute(df, operations)
    except CleaningExecutionError as exc:
        finished_at = datetime.now(timezone.utc)
        _persist_failed_cleaning_run(
            session,
            dataset_id=dataset.id,
            source_version_id=source_version.id,
            pipeline_run_id=pipeline_run_id,
            actor_id=actor.id,
            operations=operations,
            reports=exc.reports,
            rows_in=int(len(df)),
            error_message=str(exc),
            started_at=started_at,
            finished_at=finished_at,
        )
        raise

    finished_at = datetime.now(timezone.utc)
    max_ver = session.scalar(
        select(func.max(DatasetVersion.version_number)).where(DatasetVersion.dataset_id == dataset.id)
    ) or 1
    next_version_number = int(max_ver) + 1

    _, safe_filename = sanitize_filename(dataset.original_filename)
    output_storage_key = generate_storage_key(
        dataset.id,
        next_version_number,
        safe_filename,
        prefix="processed",
    )
    output_bytes, output_file_cfg = serialize_dataframe(
        exec_result.cleaned_df,
        dataset.file_format,
        sheet_name=source_cfg.get("selected_sheet"),
    )
    active_storage.put_bytes(output_storage_key, output_bytes)

    try:
        new_version = DatasetVersion(
            dataset_id=dataset.id,
            version_number=next_version_number,
            kind=VersionKind.CLEANED,
            storage_key=output_storage_key,
            parent_version_id=source_version.id,
            row_count=exec_result.rows_out,
            column_count=exec_result.columns_out,
            config_json={
                **output_file_cfg,
                "source_version_number": source_version.version_number,
            },
            created_by=actor.id,
        )
        session.add(new_version)
        session.flush()

        for idx, col_name in enumerate(exec_result.cleaned_df.columns):
            session.add(
                DatasetColumn(
                    version_id=new_version.id,
                    position=idx,
                    name=str(col_name)[:255],
                    inferred_type=_infer_column_type(exec_result.cleaned_df.iloc[:, idx]),
                )
            )

        run = CleaningRun(
            dataset_id=dataset.id,
            source_version_id=source_version.id,
            output_version_id=new_version.id,
            pipeline_run_id=pipeline_run_id,
            created_by=actor.id,
            status=RunStatus.SUCCEEDED,
            approved=True,
            config_json={
                "operations": [
                    {"operation_type": op.operation_type, "config": dict(op.config)} for op in operations
                ],
                "columns_in": exec_result.columns_in,
                "columns_out": exec_result.columns_out,
                "columns_removed": exec_result.columns_removed,
                "missing_cells_before": exec_result.missing_cells_before,
                "missing_cells_after": exec_result.missing_cells_after,
                "duplicate_rows_before": exec_result.duplicate_rows_before,
                "duplicate_rows_after": exec_result.duplicate_rows_after,
            },
            rows_in=exec_result.rows_in,
            rows_out=exec_result.rows_out,
            rows_removed=exec_result.rows_removed,
            rows_modified=exec_result.rows_modified,
            started_at=started_at,
            finished_at=finished_at,
        )
        session.add(run)
        session.flush()

        op_rows: list[CleaningOperation] = []
        for report in exec_result.operation_reports:
            op_row = CleaningOperation(
                cleaning_run_id=run.id,
                sequence=report.sequence,
                operation_type=report.operation_type,
                config_json={
                    **report.config,
                    "summary": report.summary,
                    "warnings": report.warnings,
                    "invalid_samples": report.invalid_samples,
                },
                rows_affected=report.rows_affected,
                status=report.status,
            )
            session.add(op_row)
            op_rows.append(op_row)

        dataset.status = DatasetStatus.CLEANED
        session.commit()
        session.refresh(run)
        for op_row in op_rows:
            session.refresh(op_row)
    except Exception:
        session.rollback()
        try:
            active_storage.delete(output_storage_key)
        except StorageError:
            logger.warning("Failed to remove orphan processed key %s after rollback.", output_storage_key)
        raise

    logger.info(
        "dataset_cleaned dataset_id=%s source_v=%s output_v=%s rows_in=%s rows_out=%s",
        dataset.id,
        source_version.version_number,
        new_version.version_number,
        exec_result.rows_in,
        exec_result.rows_out,
    )
    return CleaningRunDetail(
        summary=_to_run_summary(run, source_version.version_number, new_version.version_number),
        operations=tuple(_to_operation_info(op_row) for op_row in op_rows),
    )


def list_cleaning_runs(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    limit: int = 50,
) -> list[CleaningRunSummary]:
    """List cleaning runs for `dataset_id` newest first (read permission required)."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    clamped = max(1, min(limit, 200))
    runs = session.scalars(
        select(CleaningRun)
        .where(CleaningRun.dataset_id == dataset_id)
        .order_by(CleaningRun.created_at.desc(), CleaningRun.id.desc())
        .limit(clamped)
    ).all()

    version_map = _version_number_map(session, dataset_id)
    return [
        _to_run_summary(
            r,
            version_map.get(r.source_version_id, 1),
            version_map.get(r.output_version_id) if r.output_version_id else None,
        )
        for r in runs
    ]


def get_cleaning_run(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    run_id: uuid.UUID,
) -> CleaningRunDetail:
    """Retrieve one cleaning run and its operation audit records (read permission required)."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    run = session.scalar(
        select(CleaningRun).where(CleaningRun.id == run_id, CleaningRun.dataset_id == dataset_id)
    )
    if run is None:
        raise CleaningError("Cleaning run was not found for this dataset.", "run_not_found")

    ops = session.scalars(
        select(CleaningOperation)
        .where(CleaningOperation.cleaning_run_id == run.id)
        .order_by(CleaningOperation.sequence.asc())
    ).all()
    version_map = _version_number_map(session, dataset_id)
    return CleaningRunDetail(
        summary=_to_run_summary(
            run,
            version_map.get(run.source_version_id, 1),
            version_map.get(run.output_version_id) if run.output_version_id else None,
        ),
        operations=tuple(_to_operation_info(op) for op in ops),
    )


def download_dataset_version(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    storage: DatasetStorage | None = None,
) -> tuple[str, bytes]:
    """Download original or cleaned dataset version bytes after read authorization."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    version = _resolve_version(session, dataset.id, version_id=version_id)
    active_storage = _resolve_storage(dataset, storage)
    payload = active_storage.get_bytes(version.storage_key)

    if version.kind == VersionKind.ORIGINAL:
        return dataset.original_filename, payload

    p = PurePosixPath(dataset.original_filename)
    cleaned_name = f"{p.stem}_v{version.version_number}_cleaned{p.suffix}"
    return cleaned_name, payload


def _persist_failed_cleaning_run(
    session: Session,
    *,
    dataset_id: uuid.UUID,
    source_version_id: uuid.UUID,
    pipeline_run_id: uuid.UUID | None,
    actor_id: uuid.UUID,
    operations: list[OperationSpec],
    reports: list[OperationReport],
    rows_in: int,
    error_message: str,
    started_at: datetime,
    finished_at: datetime,
) -> None:
    run = CleaningRun(
        dataset_id=dataset_id,
        source_version_id=source_version_id,
        output_version_id=None,
        pipeline_run_id=pipeline_run_id,
        created_by=actor_id,
        status=RunStatus.FAILED,
        approved=True,
        config_json={
            "operations": [
                {"operation_type": op.operation_type, "config": dict(op.config)} for op in operations
            ],
            "error": error_message,
        },
        rows_in=rows_in,
        rows_out=None,
        rows_removed=None,
        rows_modified=None,
        started_at=started_at,
        finished_at=finished_at,
    )
    session.add(run)
    session.flush()
    for report in reports:
        session.add(
            CleaningOperation(
                cleaning_run_id=run.id,
                sequence=report.sequence,
                operation_type=report.operation_type,
                config_json={
                    **report.config,
                    "summary": report.summary,
                    "error": report.error_message,
                },
                rows_affected=report.rows_affected,
                status=report.status,
            )
        )
    session.commit()


def _resolve_version(
    session: Session,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None,
) -> DatasetVersion:
    if version_id is not None:
        version = session.scalar(
            select(DatasetVersion).where(
                DatasetVersion.id == version_id,
                DatasetVersion.dataset_id == dataset_id,
            )
        )
    else:
        version = session.scalar(
            select(DatasetVersion)
            .where(DatasetVersion.dataset_id == dataset_id)
            .order_by(DatasetVersion.version_number.desc())
        )
    if version is None:
        raise StorageError("Dataset version record was not found.", "version_not_found")
    return version


def _resolve_storage(dataset: Dataset, override: DatasetStorage | None) -> DatasetStorage:
    return resolve_storage_backend(dataset.storage_backend, override=override)


def _version_number_map(session: Session, dataset_id: uuid.UUID) -> dict[uuid.UUID, int]:
    rows = session.execute(
        select(DatasetVersion.id, DatasetVersion.version_number).where(DatasetVersion.dataset_id == dataset_id)
    ).all()
    return {vid: int(vnum) for vid, vnum in rows}


def _to_operation_info(op: CleaningOperation) -> CleaningOperationInfo:
    return CleaningOperationInfo(
        id=op.id,
        sequence=int(op.sequence),
        operation_type=op.operation_type,
        config_json=dict(op.config_json or {}),
        rows_affected=op.rows_affected,
        status=op.status,
    )


def _to_run_summary(
    run: CleaningRun,
    source_version_number: int,
    output_version_number: int | None,
) -> CleaningRunSummary:
    return CleaningRunSummary(
        id=run.id,
        dataset_id=run.dataset_id,
        source_version_id=run.source_version_id,
        source_version_number=source_version_number,
        output_version_id=run.output_version_id,
        output_version_number=output_version_number,
        pipeline_run_id=run.pipeline_run_id,
        status=run.status,
        approved=bool(run.approved),
        config_json=dict(run.config_json or {}),
        rows_in=run.rows_in,
        rows_out=run.rows_out,
        rows_removed=run.rows_removed,
        rows_modified=run.rows_modified,
        started_at=run.started_at,
        finished_at=run.finished_at,
        created_at=run.created_at,
    )
