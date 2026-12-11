"""Reusable task execution runner invoked by Airflow DAG tasks and tests.

Never passes DataFrames through XCom; only UUID references and compact status metadata.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.analytics.eda import FilterSpec
from backend.analytics.kpi import ColumnMapping
from backend.cleaning.operations import OperationSpec
from backend.database.models import (
    Dataset,
    DatasetVersion,
    LogLevel,
    Notification,
    NotificationLevel,
    Pipeline,
    PipelineBusinessStatus,
    PipelineLog,
    PipelineRun,
    PipelineTaskRun,
    TaskStatus,
    User,
    UserRole,
)
from backend.database.session import session_scope
from backend.ingestion.storage import DatasetStorage, resolve_storage_backend
from backend.ml.anomaly_detector import AnomalyDetectionConfig
from backend.services.analytics_service import run_analytics
from backend.services.anomaly_service import run_anomaly_detection
from backend.services.auth_service import AuthenticatedUser, to_authenticated
from backend.services.authorization import user_can_write_dataset
from backend.services.cleaning_service import apply_cleaning
from backend.services.errors import PipelineError
from backend.services.profiling_service import run_profiling
from backend.services.quality_service import run_validation

logger = logging.getLogger(__name__)

PIPELINE_TASK_ORDER: tuple[str, ...] = (
    "validate_dataset_reference",
    "profile_dataset",
    "validate_dataset",
    "clean_dataset",
    "run_analytics",
    "detect_anomalies",
    "finalize_pipeline_run",
)

MAX_XCOM_BYTES = 4096


def assert_compact_xcom(payload: dict[str, Any]) -> dict[str, Any]:
    """Guarantee XCom payloads contain compact IDs/metadata only (never DataFrames)."""
    encoded = json.dumps(payload, default=str).encode("utf-8")
    if len(encoded) > MAX_XCOM_BYTES:
        raise PipelineError("Task output exceeded compact XCom payload limit.", "xcom_too_large")
    return payload


def run_pipeline_stage(
    session: Session,
    *,
    pipeline_run_id: uuid.UUID,
    task_id: str,
    try_number: int = 1,
    active_version_id: uuid.UUID | None = None,
    storage: DatasetStorage | None = None,
) -> dict[str, Any]:
    """Execute one pipeline stage idempotently, calling existing domain services."""
    if task_id not in PIPELINE_TASK_ORDER:
        raise PipelineError(f"Unsupported pipeline task '{task_id}'.", "invalid_task")

    run = session.get(PipelineRun, pipeline_run_id)
    if run is None:
        raise PipelineError("Pipeline run was not found.", "run_not_found")
    pipeline = session.get(Pipeline, run.pipeline_id)
    if pipeline is None:
        raise PipelineError("Pipeline configuration was not found.", "pipeline_not_found")

    # Idempotency check: if this task already succeeded or skipped in an earlier attempt for this run
    existing_done = session.scalar(
        select(PipelineTaskRun).where(
            PipelineTaskRun.pipeline_run_id == run.id,
            PipelineTaskRun.task_id == task_id,
            PipelineTaskRun.status.in_((TaskStatus.SUCCESS, TaskStatus.SKIPPED)),
        )
    )
    if existing_done is not None:
        summary = dict(run.summary_json or {})
        return assert_compact_xcom(
            {
                "pipeline_run_id": str(run.id),
                "dataset_id": str(run.dataset_id),
                "version_id": str(summary.get("active_version_id") or active_version_id or run.version_id or ""),
                "task_id": task_id,
                "status": existing_done.status.value,
                "idempotent_replay": True,
            }
        )

    now = datetime.now(timezone.utc)
    if run.business_status == PipelineBusinessStatus.QUEUED:
        run.business_status = PipelineBusinessStatus.RUNNING
    if run.started_at is None:
        run.started_at = now

    task_row = session.scalar(
        select(PipelineTaskRun).where(
            PipelineTaskRun.pipeline_run_id == run.id,
            PipelineTaskRun.task_id == task_id,
            PipelineTaskRun.try_number == max(1, int(try_number)),
        )
    )
    if task_row is None:
        task_row = PipelineTaskRun(
            pipeline_run_id=run.id,
            task_id=task_id,
            status=TaskStatus.RUNNING,
            try_number=max(1, int(try_number)),
            started_at=now,
        )
        session.add(task_row)
    else:
        task_row.status = TaskStatus.RUNNING
        task_row.started_at = now
        task_row.error_message = None
    session.flush()

    actor = _resolve_actor(session, run.triggered_by, run.dataset_id)
    run_cfg = dict(run.config_json or pipeline.config_json or {})
    enabled_stages = set(run_cfg.get("enabled_stages") or ("profiling", "quality", "analytics", "anomaly"))
    summary = dict(run.summary_json or {})

    resolved_version_id = active_version_id or (
        uuid.UUID(str(summary["active_version_id"]))
        if summary.get("active_version_id")
        else run.version_id
    )

    try:
        output_meta: dict[str, Any]
        if task_id == "validate_dataset_reference":
            output_meta = _exec_validate_reference(session, actor, run, resolved_version_id, storage)
            resolved_version_id = uuid.UUID(output_meta["version_id"])
            summary["active_version_id"] = output_meta["version_id"]
            task_status = TaskStatus.SUCCESS

        elif task_id == "profile_dataset":
            if "profiling" not in enabled_stages:
                task_status = TaskStatus.SKIPPED
                output_meta = {"skipped": True}
            else:
                snap = run_profiling(
                    session,
                    actor,
                    run.dataset_id,
                    version_id=resolved_version_id,
                    pipeline_run_id=run.id,
                    storage=storage,
                )
                summary["profiling_snapshot_id"] = str(snap.summary.id)
                task_status = TaskStatus.SUCCESS
                output_meta = {"profiling_snapshot_id": str(snap.summary.id), "row_count": snap.summary.row_count}

        elif task_id == "validate_dataset":
            if "quality" not in enabled_stages:
                task_status = TaskStatus.SKIPPED
                output_meta = {"skipped": True}
            else:
                val = run_validation(
                    session,
                    actor,
                    run.dataset_id,
                    version_id=resolved_version_id,
                    pipeline_run_id=run.id,
                    storage=storage,
                )
                summary["validation_run_id"] = str(val.summary.id)
                summary["quality_score"] = val.summary.quality_score
                summary["has_critical_failure"] = val.summary.has_critical_failure
                if val.summary.has_critical_failure and bool(run_cfg.get("fail_on_critical_quality", False)):
                    raise PipelineError(
                        "Validation produced a critical data-quality failure and fail_on_critical_quality=True.",
                        "critical_quality_failure",
                    )
                task_status = TaskStatus.SUCCESS
                output_meta = {
                    "validation_run_id": str(val.summary.id),
                    "quality_score": val.summary.quality_score,
                    "has_critical_failure": val.summary.has_critical_failure,
                }

        elif task_id == "clean_dataset":
            ops_raw = run_cfg.get("cleaning_operations") or []
            if "cleaning" not in enabled_stages or not ops_raw:
                task_status = TaskStatus.SKIPPED
                output_meta = {"skipped": True, "reason": "Stage disabled or no cleaning operations configured."}
            else:
                specs = [
                    OperationSpec(str(item["operation_type"]), dict(item.get("config") or {}))
                    for item in ops_raw
                ]
                cleaned = apply_cleaning(
                    session,
                    actor,
                    run.dataset_id,
                    specs,
                    approved=True,
                    source_version_id=resolved_version_id,
                    pipeline_run_id=run.id,
                    storage=storage,
                )
                summary["cleaning_run_id"] = str(cleaned.summary.id)
                if cleaned.summary.output_version_id is not None:
                    resolved_version_id = cleaned.summary.output_version_id
                    summary["output_version_id"] = str(cleaned.summary.output_version_id)
                    summary["active_version_id"] = str(cleaned.summary.output_version_id)
                task_status = TaskStatus.SUCCESS
                output_meta = {
                    "cleaning_run_id": str(cleaned.summary.id),
                    "output_version_id": str(cleaned.summary.output_version_id or ""),
                }

        elif task_id == "run_analytics":
            if "analytics" not in enabled_stages:
                task_status = TaskStatus.SKIPPED
                output_meta = {"skipped": True}
            else:
                ana_cfg = run_cfg.get("analytics_config") or {}
                mapping = ColumnMapping(**(ana_cfg.get("mapping") or {})) if ana_cfg.get("mapping") else None
                filters = FilterSpec(**(ana_cfg.get("filters") or {})) if ana_cfg.get("filters") else None
                ana = run_analytics(
                    session,
                    actor,
                    run.dataset_id,
                    version_id=resolved_version_id,
                    pipeline_run_id=run.id,
                    filters=filters,
                    mapping=mapping,
                    storage=storage,
                )
                summary["analytics_run_id"] = str(ana.summary.id)
                task_status = TaskStatus.SUCCESS
                output_meta = {"analytics_run_id": str(ana.summary.id)}

        elif task_id == "detect_anomalies":
            if "anomaly" not in enabled_stages:
                task_status = TaskStatus.SKIPPED
                output_meta = {"skipped": True}
            else:
                anom_raw = run_cfg.get("anomaly_config") or {}
                anom_cfg = AnomalyDetectionConfig(**anom_raw) if anom_raw else AnomalyDetectionConfig()
                anom = run_anomaly_detection(
                    session,
                    actor,
                    run.dataset_id,
                    version_id=resolved_version_id,
                    pipeline_run_id=run.id,
                    config=anom_cfg,
                    storage=storage,
                )
                summary["anomaly_run_id"] = str(anom.summary.id)
                summary["anomaly_count"] = anom.summary.anomaly_count
                task_status = TaskStatus.SUCCESS
                output_meta = {
                    "anomaly_run_id": str(anom.summary.id),
                    "anomaly_count": anom.summary.anomaly_count,
                }

        else:  # finalize_pipeline_run
            task_status = TaskStatus.SUCCESS
            output_meta = _exec_finalize(session, pipeline, run, run_cfg, summary, actor)

        finished = datetime.now(timezone.utc)
        task_row.status = task_status
        task_row.finished_at = finished
        run.summary_json = summary
        _log_pipeline(
            session,
            pipeline_run_id=run.id,
            task_run_id=task_row.id,
            level=LogLevel.INFO,
            message=f"Task '{task_id}' completed with status '{task_status.value}'.",
        )
        session.commit()

        return assert_compact_xcom(
            {
                "pipeline_run_id": str(run.id),
                "dataset_id": str(run.dataset_id),
                "version_id": str(resolved_version_id or ""),
                "task_id": task_id,
                "status": task_status.value,
                **output_meta,
            }
        )
    except Exception as exc:
        session.rollback()
        record_task_failure(
            session,
            pipeline_run_id=run.id,
            task_id=task_id,
            try_number=try_number,
            error_message=str(exc),
        )
        raise


def record_task_failure(
    session: Session,
    *,
    pipeline_run_id: uuid.UUID,
    task_id: str,
    try_number: int = 1,
    error_message: str,
) -> None:
    """Persist task failure and update PipelineRun business status without corrupting upstream results."""
    now = datetime.now(timezone.utc)
    run = session.get(PipelineRun, pipeline_run_id)
    if run is None:
        return

    task_row = session.scalar(
        select(PipelineTaskRun).where(
            PipelineTaskRun.pipeline_run_id == run.id,
            PipelineTaskRun.task_id == task_id,
            PipelineTaskRun.try_number == max(1, int(try_number)),
        )
    )
    if task_row is None:
        task_row = PipelineTaskRun(
            pipeline_run_id=run.id,
            task_id=task_id,
            status=TaskStatus.FAILED,
            try_number=max(1, int(try_number)),
            started_at=now,
            finished_at=now,
            error_message=error_message[:2000],
        )
        session.add(task_row)
        session.flush()
    else:
        task_row.status = TaskStatus.FAILED
        task_row.finished_at = now
        task_row.error_message = error_message[:2000]

    # Check whether upstream stages succeeded to distinguish FAILED vs PARTIAL
    upstream_succeeded = session.scalar(
        select(PipelineTaskRun.id).where(
            PipelineTaskRun.pipeline_run_id == run.id,
            PipelineTaskRun.status == TaskStatus.SUCCESS,
        )
    )
    run.business_status = (
        PipelineBusinessStatus.PARTIAL if upstream_succeeded is not None else PipelineBusinessStatus.FAILED
    )
    run.error_message = f"[{task_id}] {error_message}"[:2000]
    run.finished_at = now

    _log_pipeline(
        session,
        pipeline_run_id=run.id,
        task_run_id=task_row.id,
        level=LogLevel.ERROR,
        message=f"Task '{task_id}' (try {try_number}) failed: {error_message[:1000]}",
    )

    pipeline = session.get(Pipeline, run.pipeline_id)
    cfg = dict((run.config_json or (pipeline.config_json if pipeline else {}) or {}))
    if run.triggered_by and bool(cfg.get("notify_on_failure", True)):
        session.add(
            Notification(
                user_id=run.triggered_by,
                title=f"Pipeline run failed at {task_id}",
                body=f"Run {str(run.id)[:8]} failed in '{task_id}': {error_message[:400]}",
                level=NotificationLevel.ERROR,
            )
        )
    session.commit()


def _exec_validate_reference(
    session: Session,
    actor: AuthenticatedUser,
    run: PipelineRun,
    version_id: uuid.UUID | None,
    storage: DatasetStorage | None,
) -> dict[str, Any]:
    if not user_can_write_dataset(session, actor, run.dataset_id):
        raise PipelineError("Caller does not have write permission for the target dataset.", "permission_denied")
    dataset = session.get(Dataset, run.dataset_id)
    if dataset is None:
        raise PipelineError("Target dataset was not found.", "dataset_not_found")
    if version_id is not None:
        version = session.scalar(
            select(DatasetVersion).where(DatasetVersion.id == version_id, DatasetVersion.dataset_id == dataset.id)
        )
    else:
        version = session.scalar(
            select(DatasetVersion)
            .where(DatasetVersion.dataset_id == dataset.id)
            .order_by(DatasetVersion.version_number.desc())
        )
    if version is None:
        raise PipelineError("Target dataset version was not found.", "version_not_found")

    active_storage = resolve_storage_backend(dataset.storage_backend, override=storage)
    if not active_storage.exists(version.storage_key):
        raise PipelineError("Dataset file payload was not found in storage.", "storage_missing")

    if run.version_id is None:
        run.version_id = version.id

    return {
        "dataset_id": str(dataset.id),
        "version_id": str(version.id),
        "storage_key": version.storage_key,
    }


def _exec_finalize(
    session: Session,
    pipeline: Pipeline,
    run: PipelineRun,
    run_cfg: dict[str, Any],
    summary: dict[str, Any],
    actor: AuthenticatedUser,
) -> dict[str, Any]:
    failed_any = session.scalar(
        select(PipelineTaskRun.id).where(
            PipelineTaskRun.pipeline_run_id == run.id,
            PipelineTaskRun.status == TaskStatus.FAILED,
        )
    )
    now = datetime.now(timezone.utc)
    if failed_any is not None:
        run.business_status = PipelineBusinessStatus.PARTIAL
    else:
        run.business_status = PipelineBusinessStatus.SUCCEEDED
    run.finished_at = now
    summary["completed_at"] = now.isoformat()

    if run.triggered_by and bool(run_cfg.get("notify_on_success", False)):
        session.add(
            Notification(
                user_id=run.triggered_by,
                title=f"Pipeline '{pipeline.name}' completed",
                body=f"Run {str(run.id)[:8]} finished with status '{run.business_status.value}'.",
                level=NotificationLevel.INFO,
            )
        )
    return {"business_status": run.business_status.value}


def _resolve_actor(session: Session, user_id: uuid.UUID | None, dataset_id: uuid.UUID) -> AuthenticatedUser:
    if user_id is not None:
        user = session.get(User, user_id)
        if user is not None and user.is_active:
            return to_authenticated(user)
    dataset = session.get(Dataset, dataset_id)
    if dataset is not None:
        owner = session.get(User, dataset.owner_id)
        if owner is not None and owner.is_active:
            return to_authenticated(owner)
    admin = session.scalar(select(User).where(User.role == UserRole.ADMIN, User.is_active.is_(True)))
    if admin is not None:
        return to_authenticated(admin)
    raise PipelineError("No active user available to authorize pipeline task.", "permission_denied")


def _log_pipeline(
    session: Session,
    *,
    pipeline_run_id: uuid.UUID,
    task_run_id: uuid.UUID | None,
    level: LogLevel,
    message: str,
) -> None:
    session.add(
        PipelineLog(
            pipeline_run_id=pipeline_run_id,
            task_run_id=task_run_id,
            level=level,
            message=message,
        )
    )


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Execute one IDQ pipeline stage.")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--try-number", type=int, default=1)
    parser.add_argument("--version-id", default=None)
    args = parser.parse_args()

    ver_uuid = uuid.UUID(args.version_id) if args.version_id else None
    with session_scope() as session:
        result = run_pipeline_stage(
            session,
            pipeline_run_id=uuid.UUID(args.run_id),
            task_id=args.task,
            try_number=args.try_number,
            active_version_id=ver_uuid,
        )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())

