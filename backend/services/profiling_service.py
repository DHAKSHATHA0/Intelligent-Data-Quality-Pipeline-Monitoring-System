"""Application service for dataset profiling snapshots and historical comparisons."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import (
    Dataset,
    DatasetVersion,
    ProfilingSnapshot,
    StorageBackend,
)
from backend.ingestion.readers import load_dataframe_from_bytes
from backend.ingestion.storage import DatasetStorage, resolve_storage_backend
from backend.profiling.comparison import compare_snapshots
from backend.profiling.profiler import DataProfiler
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset, user_can_write_dataset
from backend.services.errors import IngestionError, PermissionDenied, StorageError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProfilingSnapshotSummary:
    id: uuid.UUID
    dataset_id: uuid.UUID
    version_id: uuid.UUID
    version_number: int
    pipeline_run_id: uuid.UUID | None
    row_count: int
    column_count: int
    duplicate_row_count: int
    memory_usage_bytes: int
    total_missing_pct: float
    created_at: datetime


@dataclass(frozen=True)
class ProfilingSnapshotDetail:
    summary: ProfilingSnapshotSummary
    profile_json: dict[str, Any]


@dataclass(frozen=True)
class SnapshotComparisonResult:
    baseline: ProfilingSnapshotSummary
    current: ProfilingSnapshotSummary
    comparison: dict[str, Any]


def run_profiling(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None = None,
    pipeline_run_id: uuid.UUID | None = None,
    storage: DatasetStorage | None = None,
    profiler: DataProfiler | None = None,
) -> ProfilingSnapshotDetail:
    """Load a dataset version from storage, compute profiling stats, and save a snapshot."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission to profile it.")

    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have write permission to profile it.")

    version = _resolve_version(session, dataset.id, version_id=version_id)
    active_storage = _resolve_storage(dataset, storage)
    raw_bytes = active_storage.get_bytes(version.storage_key)

    config = version.config_json or {}
    df, _read_cfg = load_dataframe_from_bytes(
        dataset.file_format,
        raw_bytes,
        sheet_name=config.get("selected_sheet"),
        encoding=config.get("encoding"),
    )

    active_profiler = profiler or DataProfiler()
    profile_json = active_profiler.profile_dataframe(df)
    ds_stats = profile_json["dataset"]

    snapshot = ProfilingSnapshot(
        dataset_id=dataset.id,
        version_id=version.id,
        pipeline_run_id=pipeline_run_id,
        row_count=int(ds_stats["row_count"]),
        column_count=int(ds_stats["column_count"]),
        duplicate_row_count=int(ds_stats["duplicate_row_count"]),
        profile_json=profile_json,
    )
    session.add(snapshot)
    session.commit()
    session.refresh(snapshot)

    logger.info(
        "dataset_profiled dataset_id=%s version_id=%s snapshot_id=%s rows=%s cols=%s",
        dataset.id,
        version.id,
        snapshot.id,
        snapshot.row_count,
        snapshot.column_count,
    )
    summary = _to_summary(snapshot, version.version_number)
    return ProfilingSnapshotDetail(summary=summary, profile_json=snapshot.profile_json)


def list_profiling_snapshots(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    limit: int = 50,
) -> list[ProfilingSnapshotSummary]:
    """List saved profiling snapshots for a dataset ordered newest first."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    clamped_limit = max(1, min(limit, 200))
    rows = session.execute(
        select(ProfilingSnapshot, DatasetVersion.version_number)
        .join(DatasetVersion, DatasetVersion.id == ProfilingSnapshot.version_id)
        .where(ProfilingSnapshot.dataset_id == dataset_id)
        .order_by(ProfilingSnapshot.created_at.desc(), ProfilingSnapshot.id.desc())
        .limit(clamped_limit)
    ).all()
    return [_to_summary(snap, version_num) for snap, version_num in rows]


def get_profiling_snapshot(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    snapshot_id: uuid.UUID,
) -> ProfilingSnapshotDetail:
    """Retrieve a single profiling snapshot after read authorization."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    row = session.execute(
        select(ProfilingSnapshot, DatasetVersion.version_number)
        .join(DatasetVersion, DatasetVersion.id == ProfilingSnapshot.version_id)
        .where(
            ProfilingSnapshot.id == snapshot_id,
            ProfilingSnapshot.dataset_id == dataset_id,
        )
    ).one_or_none()
    if row is None:
        raise IngestionError("Profiling snapshot was not found for this dataset.", "snapshot_not_found")
    snap, version_num = row
    return ProfilingSnapshotDetail(summary=_to_summary(snap, version_num), profile_json=snap.profile_json)


def compare_profiling_snapshots(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    baseline_snapshot_id: uuid.UUID,
    current_snapshot_id: uuid.UUID,
) -> SnapshotComparisonResult:
    """Compare two stored snapshots belonging to `dataset_id`."""
    baseline = get_profiling_snapshot(session, actor, dataset_id, baseline_snapshot_id)
    current = get_profiling_snapshot(session, actor, dataset_id, current_snapshot_id)
    diff = compare_snapshots(baseline.profile_json, current.profile_json)
    return SnapshotComparisonResult(
        baseline=baseline.summary,
        current=current.summary,
        comparison=diff,
    )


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


def _to_summary(snap: ProfilingSnapshot, version_number: int) -> ProfilingSnapshotSummary:
    ds_stats = (snap.profile_json or {}).get("dataset", {})
    return ProfilingSnapshotSummary(
        id=snap.id,
        dataset_id=snap.dataset_id,
        version_id=snap.version_id,
        version_number=version_number,
        pipeline_run_id=snap.pipeline_run_id,
        row_count=snap.row_count,
        column_count=snap.column_count,
        duplicate_row_count=snap.duplicate_row_count,
        memory_usage_bytes=int(ds_stats.get("memory_usage_bytes", 0)),
        total_missing_pct=float(ds_stats.get("total_missing_pct", 0.0)),
        created_at=snap.created_at,
    )
