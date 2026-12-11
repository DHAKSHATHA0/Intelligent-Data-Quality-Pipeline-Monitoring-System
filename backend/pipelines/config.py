"""Validation for pipeline definitions, schedules, retry bounds, and stage configs."""

from __future__ import annotations

import re
from typing import Any

from backend.cleaning.operations import OperationSpec, validate_operations
from backend.services.errors import PipelineError

VALID_STAGES: tuple[str, ...] = ("profiling", "quality", "cleaning", "analytics", "anomaly")
DEFAULT_ENABLED_STAGES: tuple[str, ...] = ("profiling", "quality", "analytics", "anomaly")
AIRFLOW_SCHEDULE_PRESETS: frozenset[str] = frozenset({"@once", "@hourly", "@daily", "@weekly", "@monthly"})
_CRON_FIELD_RE = re.compile(r"^[0-9*,/\-]+$")


def validate_schedule_expression(schedule: str | None) -> str | None:
    """Validate None (manual), preset (@daily, ...), or a 5-field cron expression."""
    if schedule is None:
        return None
    cleaned = " ".join(schedule.strip().split())
    if not cleaned:
        return None
    if cleaned in AIRFLOW_SCHEDULE_PRESETS:
        return cleaned
    parts = cleaned.split(" ")
    if len(parts) != 5 or not all(_CRON_FIELD_RE.fullmatch(part) for part in parts):
        raise PipelineError(
            "Schedule must be empty (manual), a preset (@hourly, @daily, @weekly, @monthly), "
            "or a 5-field cron expression (e.g. '0 6 * * *').",
            "invalid_schedule",
        )
    return cleaned


def validate_pipeline_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize pipeline `config_json` without allowing arbitrary code."""
    raw = dict(config or {})

    stages_raw = raw.get("enabled_stages", list(DEFAULT_ENABLED_STAGES))
    if not isinstance(stages_raw, list) or not stages_raw:
        raise PipelineError("Select at least one processing stage.", "invalid_pipeline_config")
    stages: list[str] = []
    for stage in stages_raw:
        s = str(stage).strip().lower()
        if s not in VALID_STAGES:
            raise PipelineError(f"Unsupported pipeline stage '{stage}'.", "invalid_pipeline_config")
        if s not in stages:
            stages.append(s)

    retries = int(raw.get("retries", 1))
    if retries < 0 or retries > 10:
        raise PipelineError("Retries must be between 0 and 10.", "invalid_pipeline_config")

    retry_delay = int(raw.get("retry_delay_seconds", 30))
    if retry_delay < 5 or retry_delay > 3600:
        raise PipelineError("Retry delay must be between 5 and 3600 seconds.", "invalid_pipeline_config")

    timeout_sec = int(raw.get("execution_timeout_seconds", 600))
    if timeout_sec < 30 or timeout_sec > 7200:
        raise PipelineError("Execution timeout must be between 30 and 7200 seconds.", "invalid_pipeline_config")

    cleaning_ops_raw = raw.get("cleaning_operations", [])
    if not isinstance(cleaning_ops_raw, list):
        raise PipelineError("cleaning_operations must be a list of operation dicts.", "invalid_pipeline_config")
    if cleaning_ops_raw:
        specs = [
            OperationSpec(str(item.get("operation_type", "")), dict(item.get("config") or {}))
            for item in cleaning_ops_raw
            if isinstance(item, dict)
        ]
        if len(specs) != len(cleaning_ops_raw):
            raise PipelineError("Invalid cleaning operation entry.", "invalid_pipeline_config")
        validate_operations(specs)

    analytics_cfg = raw.get("analytics_config", {})
    if not isinstance(analytics_cfg, dict):
        raise PipelineError("analytics_config must be a JSON object.", "invalid_pipeline_config")

    anomaly_cfg = raw.get("anomaly_config", {})
    if not isinstance(anomaly_cfg, dict):
        raise PipelineError("anomaly_config must be a JSON object.", "invalid_pipeline_config")

    version_id = raw.get("version_id")
    if version_id is not None:
        version_id = str(version_id).strip() or None

    return {
        "version_id": version_id,
        "enabled_stages": stages,
        "cleaning_operations": cleaning_ops_raw,
        "analytics_config": analytics_cfg,
        "anomaly_config": anomaly_cfg,
        "retries": retries,
        "retry_delay_seconds": retry_delay,
        "execution_timeout_seconds": timeout_sec,
        "fail_on_critical_quality": bool(raw.get("fail_on_critical_quality", False)),
        "allow_concurrent_runs": bool(raw.get("allow_concurrent_runs", False)),
        "notify_on_failure": bool(raw.get("notify_on_failure", True)),
        "notify_on_success": bool(raw.get("notify_on_success", False)),
    }

