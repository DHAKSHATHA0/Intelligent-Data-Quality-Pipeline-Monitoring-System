"""Application service for pipeline definitions, scheduling, Airflow triggering, and run sync."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import get_settings
from backend.database.models import (
    Dataset,
    DatasetVersion,
    LogLevel,
    Pipeline,
    PipelineBusinessStatus,
    PipelineLog,
    PipelineRun,
    PipelineTaskRun,
    TaskStatus,
    User,
    UserRole,
)
from backend.pipelines.airflow_client import AirflowClient, AirflowHealth
from backend.pipelines.config import validate_pipeline_config, validate_schedule_expression
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import (
    user_can_manage_pipelines,
    user_can_read_dataset,
    user_can_write_dataset,
)
from backend.services.errors import PermissionDenied, PipelineError

logger = logging.getLogger(__name__)

_AIRFLOW_TO_TASK_STATUS: dict[str, TaskStatus] = {
    "queued": TaskStatus.QUEUED,
    "scheduled": TaskStatus.QUEUED,
    "running": TaskStatus.RUNNING,
    "success": TaskStatus.SUCCESS,
    "failed": TaskStatus.FAILED,
    "upstream_failed": TaskStatus.FAILED,
    "skipped": TaskStatus.SKIPPED,
    "up_for_retry": TaskStatus.UP_FOR_RETRY,
}


@dataclass(frozen=True)
class PipelineInfo:
    id: uuid.UUID
    name: str
    description: str
    dataset_id: uuid.UUID | None
    owner_id: uuid.UUID | None
    schedule: str | None
    config_json: dict[str, Any]
    is_active: bool
    is_paused: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PipelineTaskRunInfo:
    id: uuid.UUID
    task_id: str
    status: TaskStatus
    try_number: int
    started_at: datetime | None
    finished_at: datetime | None
    duration_seconds: float | None
    error_message: str | None


@dataclass(frozen=True)
class PipelineLogInfo:
    id: uuid.UUID
    task_run_id: uuid.UUID | None
    level: LogLevel
    message: str
    created_at: datetime


@dataclass(frozen=True)
class PipelineRunSummary:
    id: uuid.UUID
    pipeline_id: uuid.UUID
    pipeline_name: str
    dataset_id: uuid.UUID
    version_id: uuid.UUID | None
    airflow_dag_id: str | None
    airflow_dag_run_id: str | None
    business_status: PipelineBusinessStatus
    config_json: dict[str, Any]
    summary_json: dict[str, Any]
    started_at: datetime | None
    finished_at: datetime | None
    duration_seconds: float | None
    error_message: str | None
    created_at: datetime


@dataclass(frozen=True)
class PipelineRunDetail:
    summary: PipelineRunSummary
    tasks: tuple[PipelineTaskRunInfo, ...]
    logs: tuple[PipelineLogInfo, ...]


def get_airflow_health(client: AirflowClient | None = None) -> AirflowHealth:
    """Return Airflow health without throwing when Airflow is offline."""
    return (client or AirflowClient()).health()


def create_pipeline(
    session: Session,
    actor: AuthenticatedUser,
    *,
    name: str,
    description: str,
    dataset_id: uuid.UUID,
    schedule: str | None = None,
    config: dict[str, Any] | None = None,
) -> PipelineInfo:
    """Create a configurable pipeline bound to an authorized dataset."""
    _require_pipeline_manager(actor)
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission.")

    cleaned_name = " ".join(name.split())
    if len(cleaned_name) < 2 or len(cleaned_name) > 120:
        raise PipelineError("Pipeline name must be between 2 and 120 characters.", "invalid_pipeline_config")
    cleaned_desc = " ".join(description.split()) or f"Pipeline for dataset {dataset_id}"

    existing = session.scalar(select(Pipeline.id).where(Pipeline.name == cleaned_name))
    if existing is not None:
        raise PipelineError(f"A pipeline named '{cleaned_name}' already exists.", "duplicate_pipeline")

    validated_schedule = validate_schedule_expression(schedule)
    validated_cfg = validate_pipeline_config(config)

    if validated_cfg.get("version_id"):
        ver_uuid = _parse_uuid(validated_cfg["version_id"], "version_id")
        ver = session.scalar(
            select(DatasetVersion).where(DatasetVersion.id == ver_uuid, DatasetVersion.dataset_id == dataset_id)
        )
        if ver is None:
            raise PipelineError("Selected dataset version does not belong to this dataset.", "invalid_version")

    pipeline = Pipeline(
        name=cleaned_name,
        description=cleaned_desc,
        dataset_id=dataset_id,
        owner_id=actor.id,
        schedule=validated_schedule,
        config_json=validated_cfg,
        is_active=True,
        is_paused=False,
    )
    session.add(pipeline)
    session.commit()
    session.refresh(pipeline)
    return _to_pipeline_info(pipeline)


def update_pipeline(
    session: Session,
    actor: AuthenticatedUser,
    pipeline_id: uuid.UUID,
    *,
    description: str | None = None,
    schedule: str | None = None,
    clear_schedule: bool = False,
    config: dict[str, Any] | None = None,
    is_active: bool | None = None,
    is_paused: bool | None = None,
) -> PipelineInfo:
    """Update pipeline schedule, active/paused state, or stage configuration."""
    _require_pipeline_manager(actor)
    pipeline = session.get(Pipeline, pipeline_id)
    if pipeline is None:
        raise PipelineError("Pipeline was not found.", "pipeline_not_found")
    if pipeline.dataset_id is not None and not user_can_write_dataset(session, actor, pipeline.dataset_id):
        raise PermissionDenied("You do not have write permission for this pipeline's dataset.")

    if description is not None:
        pipeline.description = " ".join(description.split()) or pipeline.description
    if clear_schedule:
        pipeline.schedule = None
    elif schedule is not None:
        pipeline.schedule = validate_schedule_expression(schedule)
    if config is not None:
        pipeline.config_json = validate_pipeline_config(config)
    if is_active is not None:
        pipeline.is_active = bool(is_active)
    if is_paused is not None:
        pipeline.is_paused = bool(is_paused)

    session.commit()
    session.refresh(pipeline)
    return _to_pipeline_info(pipeline)


def list_pipelines(session: Session, actor: AuthenticatedUser) -> list[PipelineInfo]:
    """List pipelines whose datasets `actor` can read (plus system pipeline for managers)."""
    if not actor.is_active:
        return []
    rows = session.scalars(select(Pipeline).order_by(Pipeline.created_at.desc(), Pipeline.name.asc())).all()
    visible: list[PipelineInfo] = []
    for p in rows:
        if p.dataset_id is None:
            if actor.role in {UserRole.ADMIN, UserRole.DATA_ENGINEER}:
                visible.append(_to_pipeline_info(p))
        elif user_can_read_dataset(session, actor, p.dataset_id):
            visible.append(_to_pipeline_info(p))
    return visible


def trigger_pipeline_run(
    session: Session,
    actor: AuthenticatedUser,
    pipeline_id: uuid.UUID,
    *,
    dataset_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    airflow_client: AirflowClient | None = None,
    ignore_paused: bool = False,
) -> PipelineRunSummary:
    """Create a QUEUED PipelineRun and submit it to Apache Airflow (never marks SUCCEEDED on trigger)."""
    _require_pipeline_manager(actor)
    pipeline = session.get(Pipeline, pipeline_id)
    if pipeline is None:
        raise PipelineError("Pipeline was not found.", "pipeline_not_found")
    if not pipeline.is_active:
        raise PipelineError("Pipeline is disabled. Enable it before triggering.", "pipeline_disabled")
    if pipeline.is_paused and not ignore_paused:
        raise PipelineError("Pipeline is paused. Resume it before triggering.", "pipeline_paused")

    target_dataset_id = dataset_id or pipeline.dataset_id
    if target_dataset_id is None:
        raise PipelineError("Select a dataset to run this pipeline on.", "dataset_required")
    if not user_can_write_dataset(session, actor, target_dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission.")

    dataset = session.get(Dataset, target_dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have write permission.")

    cfg = validate_pipeline_config(pipeline.config_json)
    resolved_ver_id = version_id or (_parse_uuid(cfg["version_id"], "version_id") if cfg.get("version_id") else None)
    if resolved_ver_id is None:
        latest = session.scalar(
            select(DatasetVersion)
            .where(DatasetVersion.dataset_id == dataset.id)
            .order_by(DatasetVersion.version_number.desc())
        )
        resolved_ver_id = latest.id if latest else None

    if not cfg.get("allow_concurrent_runs", False):
        active_run = session.scalar(
            select(PipelineRun.id).where(
                PipelineRun.pipeline_id == pipeline.id,
                PipelineRun.dataset_id == dataset.id,
                PipelineRun.business_status.in_(
                    (PipelineBusinessStatus.QUEUED, PipelineBusinessStatus.RUNNING)
                ),
            )
        )
        if active_run is not None:
            raise PipelineError(
                "An active pipeline run is already queued or running for this dataset.",
                "duplicate_run",
            )

    settings = get_settings()
    dag_id = settings.airflow_dag_id
    run_uuid = uuid.uuid4()
    dag_run_id = f"idq_{str(run_uuid).replace('-', '')[:20]}"

    run = PipelineRun(
        id=run_uuid,
        pipeline_id=pipeline.id,
        dataset_id=dataset.id,
        version_id=resolved_ver_id,
        airflow_dag_id=dag_id,
        airflow_dag_run_id=dag_run_id,
        business_status=PipelineBusinessStatus.QUEUED,
        triggered_by=actor.id,
        config_json=cfg,
        summary_json={"active_version_id": str(resolved_ver_id) if resolved_ver_id else None},
    )
    session.add(run)
    session.flush()
    session.add(
        PipelineLog(
            pipeline_run_id=run.id,
            task_run_id=None,
            level=LogLevel.INFO,
            message=f"Queued pipeline '{pipeline.name}' for Airflow DAG '{dag_id}' ({dag_run_id}).",
        )
    )
    session.commit()

    client = airflow_client or AirflowClient(settings)
    try:
        client.trigger_dag(
            dag_id,
            dag_run_id,
            conf={
                "pipeline_run_id": str(run.id),
                "pipeline_id": str(pipeline.id),
                "dataset_id": str(dataset.id),
                "version_id": str(resolved_ver_id) if resolved_ver_id else None,
                "retries": cfg["retries"],
                "retry_delay_seconds": cfg["retry_delay_seconds"],
                "execution_timeout_seconds": cfg["execution_timeout_seconds"],
            },
        )
    except PipelineError as exc:
        run.business_status = PipelineBusinessStatus.FAILED
        run.error_message = str(exc)
        run.finished_at = datetime.now(timezone.utc)
        session.add(
            PipelineLog(
                pipeline_run_id=run.id,
                task_run_id=None,
                level=LogLevel.ERROR,
                message=f"Airflow submission failed: {exc}",
            )
        )
        session.commit()
        raise

    session.refresh(run)
    return _to_run_summary(run, pipeline.name)


def sync_pipeline_run_status(
    session: Session,
    actor: AuthenticatedUser,
    run_id: uuid.UUID,
    *,
    airflow_client: AirflowClient | None = None,
) -> PipelineRunDetail:
    """Reconcile application PipelineRun and PipelineTaskRun rows with Airflow REST API state."""
    run = session.get(PipelineRun, run_id)
    if run is None or not user_can_read_dataset(session, actor, run.dataset_id):
        raise PermissionDenied("Pipeline run not found or access denied.")

    if run.airflow_dag_id and run.airflow_dag_run_id:
        client = airflow_client or AirflowClient()
        dag_run = client.get_dag_run(run.airflow_dag_id, run.airflow_dag_run_id)
        task_instances = client.list_task_instances(run.airflow_dag_id, run.airflow_dag_run_id)

        for ti in task_instances:
            t_id = str(ti.get("task_id", ""))
            state = str(ti.get("state") or "").lower()
            mapped = _AIRFLOW_TO_TASK_STATUS.get(state)
            try_num = max(1, int(ti.get("try_number") or 1))
            if not t_id or mapped is None:
                continue

            existing_task = session.scalar(
                select(PipelineTaskRun).where(
                    PipelineTaskRun.pipeline_run_id == run.id,
                    PipelineTaskRun.task_id == t_id,
                    PipelineTaskRun.try_number == try_num,
                )
            )
            if existing_task is None:
                session.add(
                    PipelineTaskRun(
                        pipeline_run_id=run.id,
                        task_id=t_id,
                        status=mapped,
                        try_number=try_num,
                        started_at=_parse_iso(ti.get("start_date")),
                        finished_at=_parse_iso(ti.get("end_date")),
                    )
                )
            elif existing_task.status not in {TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.SKIPPED}:
                existing_task.status = mapped
                existing_task.started_at = existing_task.started_at or _parse_iso(ti.get("start_date"))
                existing_task.finished_at = existing_task.finished_at or _parse_iso(ti.get("end_date"))

        dag_state = str(dag_run.get("state") or "").lower()
        if dag_state == "running" and run.business_status == PipelineBusinessStatus.QUEUED:
            run.business_status = PipelineBusinessStatus.RUNNING
            run.started_at = run.started_at or _parse_iso(dag_run.get("start_date"))
        elif dag_state == "failed" and run.business_status in {PipelineBusinessStatus.QUEUED, PipelineBusinessStatus.RUNNING}:
            run.business_status = PipelineBusinessStatus.FAILED
            run.finished_at = run.finished_at or _parse_iso(dag_run.get("end_date")) or datetime.now(timezone.utc)
        elif dag_state == "success" and run.business_status in {PipelineBusinessStatus.QUEUED, PipelineBusinessStatus.RUNNING}:
            run.business_status = PipelineBusinessStatus.SUCCEEDED
            run.finished_at = run.finished_at or _parse_iso(dag_run.get("end_date")) or datetime.now(timezone.utc)

        session.commit()

    return get_pipeline_run(session, actor, run_id)


def list_pipeline_runs(
    session: Session,
    actor: AuthenticatedUser,
    *,
    dataset_id: uuid.UUID | None = None,
    pipeline_id: uuid.UUID | None = None,
    limit: int = 50,
) -> list[PipelineRunSummary]:
    """List pipeline runs visible to `actor` newest first."""
    if not actor.is_active:
        return []
    if dataset_id is not None and not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or access denied.")

    stmt = (
        select(PipelineRun, Pipeline.name)
        .join(Pipeline, Pipeline.id == PipelineRun.pipeline_id)
        .order_by(PipelineRun.created_at.desc(), PipelineRun.id.desc())
        .limit(max(1, min(limit, 200)))
    )
    if dataset_id is not None:
        stmt = stmt.where(PipelineRun.dataset_id == dataset_id)
    if pipeline_id is not None:
        stmt = stmt.where(PipelineRun.pipeline_id == pipeline_id)

    rows = session.execute(stmt).all()
    return [
        _to_run_summary(run, pname)
        for run, pname in rows
        if user_can_read_dataset(session, actor, run.dataset_id)
    ]


def get_pipeline_run(
    session: Session,
    actor: AuthenticatedUser,
    run_id: uuid.UUID,
) -> PipelineRunDetail:
    """Retrieve a pipeline run with task executions and application logs."""
    row = session.execute(
        select(PipelineRun, Pipeline.name)
        .join(Pipeline, Pipeline.id == PipelineRun.pipeline_id)
        .where(PipelineRun.id == run_id)
    ).one_or_none()
    if row is None or not user_can_read_dataset(session, actor, row[0].dataset_id):
        raise PermissionDenied("Pipeline run not found or access denied.")
    run, pname = row

    tasks = session.scalars(
        select(PipelineTaskRun)
        .where(PipelineTaskRun.pipeline_run_id == run.id)
        .order_by(PipelineTaskRun.created_at.asc(), PipelineTaskRun.try_number.asc())
    ).all()
    logs = session.scalars(
        select(PipelineLog)
        .where(PipelineLog.pipeline_run_id == run.id)
        .order_by(PipelineLog.created_at.asc())
    ).all()

    return PipelineRunDetail(
        summary=_to_run_summary(run, pname),
        tasks=tuple(_to_task_info(t) for t in tasks),
        logs=tuple(
            PipelineLogInfo(
                id=lg.id,
                task_run_id=lg.task_run_id,
                level=lg.level,
                message=lg.message,
                created_at=lg.created_at,
            )
            for lg in logs
        ),
    )


def fetch_airflow_task_log(
    session: Session,
    actor: AuthenticatedUser,
    run_id: uuid.UUID,
    task_id: str,
    try_number: int = 1,
    *,
    airflow_client: AirflowClient | None = None,
) -> str:
    """Fetch Airflow worker log for an authorized pipeline run."""
    run = session.get(PipelineRun, run_id)
    if run is None or not user_can_read_dataset(session, actor, run.dataset_id):
        raise PermissionDenied("Pipeline run not found or access denied.")
    if not run.airflow_dag_id or not run.airflow_dag_run_id:
        raise PipelineError("This run has no linked Airflow DAG run.", "airflow_unavailable")
    return (airflow_client or AirflowClient()).get_task_log(
        run.airflow_dag_id,
        run.airflow_dag_run_id,
        task_id,
        try_number=try_number,
    )


def retry_pipeline_run(
    session: Session,
    actor: AuthenticatedUser,
    run_id: uuid.UUID,
    *,
    airflow_client: AirflowClient | None = None,
) -> PipelineRunSummary:
    """Trigger a new run for the same pipeline, dataset, and version."""
    run = session.get(PipelineRun, run_id)
    if run is None:
        raise PermissionDenied("Pipeline run not found or access denied.")
    return trigger_pipeline_run(
        session,
        actor,
        run.pipeline_id,
        dataset_id=run.dataset_id,
        version_id=run.version_id,
        airflow_client=airflow_client,
    )


def _require_pipeline_manager(actor: AuthenticatedUser) -> None:
    if not user_can_manage_pipelines(actor):
        raise PermissionDenied("Only active administrators or data engineers can manage pipelines.")


def _parse_uuid(raw: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except ValueError as exc:
        raise PipelineError(f"Invalid UUID for {label}.", "invalid_pipeline_config") from exc


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _duration(started: datetime | None, finished: datetime | None) -> float | None:
    if started is None or finished is None:
        return None
    return round((finished - started).total_seconds(), 2)


def _to_pipeline_info(p: Pipeline) -> PipelineInfo:
    return PipelineInfo(
        id=p.id,
        name=p.name,
        description=p.description,
        dataset_id=p.dataset_id,
        owner_id=p.owner_id,
        schedule=p.schedule,
        config_json=dict(p.config_json or {}),
        is_active=bool(p.is_active),
        is_paused=bool(p.is_paused),
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


def _to_task_info(t: PipelineTaskRun) -> PipelineTaskRunInfo:
    return PipelineTaskRunInfo(
        id=t.id,
        task_id=t.task_id,
        status=t.status,
        try_number=int(t.try_number),
        started_at=t.started_at,
        finished_at=t.finished_at,
        duration_seconds=_duration(t.started_at, t.finished_at),
        error_message=t.error_message,
    )


def _to_run_summary(run: PipelineRun, pipeline_name: str) -> PipelineRunSummary:
    return PipelineRunSummary(
        id=run.id,
        pipeline_id=run.pipeline_id,
        pipeline_name=pipeline_name,
        dataset_id=run.dataset_id,
        version_id=run.version_id,
        airflow_dag_id=run.airflow_dag_id,
        airflow_dag_run_id=run.airflow_dag_run_id,
        business_status=run.business_status,
        config_json=dict(run.config_json or {}),
        summary_json=dict(run.summary_json or {}),
        started_at=run.started_at,
        finished_at=run.finished_at,
        duration_seconds=_duration(run.started_at, run.finished_at),
        error_message=run.error_message,
        created_at=run.created_at,
    )

