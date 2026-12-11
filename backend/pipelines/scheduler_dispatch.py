"""Schedule evaluation and automatic dispatch for active, unpaused pipelines."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.database.models import Pipeline, PipelineRun, User, UserRole
from backend.pipelines.airflow_client import AirflowClient
from backend.services.auth_service import to_authenticated
from backend.services.errors import PipelineError
from backend.services.pipeline_service import trigger_pipeline_run

logger = logging.getLogger(__name__)

_PRESETS: dict[str, str] = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


def is_schedule_due(
    schedule: str,
    last_run_at: datetime | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True if a cron/preset schedule has a matching trigger minute since `last_run_at`."""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(second=0, microsecond=0)
    cleaned = " ".join(schedule.strip().split())
    if cleaned == "@once":
        return last_run_at is None

    expr = _PRESETS.get(cleaned, cleaned)
    parts = expr.split(" ")
    if len(parts) != 5:
        return False

    minutes = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    days = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    # Cron dow: 0 or 7 is Sunday; Python weekday(): Monday=0 .. Sunday=6
    dows = _parse_cron_field(parts[4], 0, 7)
    py_dows = {6 if d in {0, 7} else d - 1 for d in dows}

    if not (minutes and hours and days and months and py_dows):
        return False

    # Walk backwards up to 24 hours (1440 minutes) to find the latest scheduled fire time <= current
    cutoff = (
        last_run_at.astimezone(timezone.utc)
        if last_run_at is not None
        else current - timedelta(minutes=60)
    )
    for delta_min in range(0, 1440):
        candidate = current - timedelta(minutes=delta_min)
        if candidate <= cutoff:
            return False
        if (
            candidate.minute in minutes
            and candidate.hour in hours
            and candidate.day in days
            and candidate.month in months
            and candidate.weekday() in py_dows
        ):
            return True
    return False


def dispatch_due_scheduled_pipelines(
    session: Session,
    *,
    now: datetime | None = None,
    airflow_client: AirflowClient | None = None,
) -> list[str]:
    """Check active, unpaused scheduled pipelines and trigger runs that are due."""
    pipelines = session.scalars(
        select(Pipeline).where(
            Pipeline.is_active.is_(True),
            Pipeline.is_paused.is_(False),
            Pipeline.schedule.is_not(None),
            Pipeline.dataset_id.is_not(None),
        )
    ).all()

    triggered_ids: list[str] = []
    for pipeline in pipelines:
        if not pipeline.schedule or pipeline.dataset_id is None:
            continue
        last_created = session.scalar(
            select(func.max(PipelineRun.created_at)).where(PipelineRun.pipeline_id == pipeline.id)
        )
        if not is_schedule_due(pipeline.schedule, last_created, now=now):
            continue

        actor = _resolve_scheduler_actor(session, pipeline.owner_id)
        if actor is None:
            continue
        try:
            summary = trigger_pipeline_run(
                session,
                actor,
                pipeline.id,
                dataset_id=pipeline.dataset_id,
                airflow_client=airflow_client,
            )
            triggered_ids.append(str(summary.id))
        except PipelineError as exc:
            logger.info("schedule_skip pipeline_id=%s reason=%s", pipeline.id, exc.code)
    return triggered_ids


def _resolve_scheduler_actor(session: Session, owner_id: uuid.UUID | None):
    user = session.get(User, owner_id) if owner_id else None
    if user is not None and user.is_active and user.role in {UserRole.ADMIN, UserRole.DATA_ENGINEER}:
        return to_authenticated(user)
    admin = session.scalar(select(User).where(User.role == UserRole.ADMIN, User.is_active.is_(True)))
    return to_authenticated(admin) if admin is not None else None


def _parse_cron_field(token: str, min_val: int, max_val: int) -> set[int]:
    result: set[int] = set()
    for part in token.split(","):
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = max(1, int(step_str))
        else:
            base = part
        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            lo_str, hi_str = base.split("-", 1)
            start, end = int(lo_str), int(hi_str)
        else:
            val = int(base)
            start, end = val, val
        for num in range(max(min_val, start), min(max_val, end) + 1, step):
            result.add(num)
    return result

