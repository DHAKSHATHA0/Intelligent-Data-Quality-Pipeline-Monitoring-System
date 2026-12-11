"""Unit tests for Phase 8 pipeline configs, DAG structure, XCom bounds, and scheduling."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend.core.config import Settings
from backend.pipelines.airflow_client import AirflowClient
from backend.pipelines.config import validate_pipeline_config, validate_schedule_expression
from backend.pipelines.scheduler_dispatch import is_schedule_due
from backend.pipelines.task_runner import PIPELINE_TASK_ORDER, assert_compact_xcom
from backend.services.errors import PipelineError


def test_dag_files_parse_and_define_expected_tasks_and_dependencies() -> None:
    root = Path(__file__).resolve().parents[2]
    main_dag_src = (root / "airflow" / "dags" / "data_quality_pipeline.py").read_text(encoding="utf-8")
    tree = ast.parse(main_dag_src)
    assert "data_quality_pipeline" in main_dag_src
    for task_name in PIPELINE_TASK_ORDER:
        assert task_name in main_dag_src
    assert "TriggerRule.ALL_DONE" in main_dag_src
    assert "on_failure_callback" in main_dag_src
    assert tree is not None

    sched_src = (root / "airflow" / "dags" / "pipeline_schedule_dispatcher.py").read_text(encoding="utf-8")
    ast.parse(sched_src)
    assert "pipeline_schedule_dispatcher" in sched_src


def test_pipeline_config_and_schedule_validation() -> None:
    assert validate_schedule_expression(None) is None
    assert validate_schedule_expression("  ") is None
    assert validate_schedule_expression("@daily") == "@daily"
    assert validate_schedule_expression("0 6 * * 1-5") == "0 6 * * 1-5"

    for bad_sched in ("every day", "* * *", "invalid cron expr here"):
        with pytest.raises(PipelineError):
            validate_schedule_expression(bad_sched)

    cfg = validate_pipeline_config(
        {
            "enabled_stages": ["profiling", "quality", "cleaning"],
            "cleaning_operations": [{"operation_type": "remove_duplicates", "config": {"keep": "first"}}],
            "retries": 2,
            "retry_delay_seconds": 15,
            "execution_timeout_seconds": 120,
        }
    )
    assert cfg["retries"] == 2
    assert cfg["enabled_stages"] == ["profiling", "quality", "cleaning"]

    with pytest.raises(PipelineError):
        validate_pipeline_config({"enabled_stages": ["unknown_stage"]})
    with pytest.raises(PipelineError):
        validate_pipeline_config({"retries": 99})
    with pytest.raises(PipelineError):
        validate_pipeline_config({"execution_timeout_seconds": 5})


def test_xcom_payload_size_guard_and_schedule_due_logic() -> None:
    compact = assert_compact_xcom({"pipeline_run_id": "abc", "version_id": "v1", "status": "success"})
    assert compact["status"] == "success"

    with pytest.raises(PipelineError) as exc:
        assert_compact_xcom({"huge": "x" * 5000})
    assert exc.value.code == "xcom_too_large"

    now = datetime(2026, 11, 27, 10, 5, tzinfo=timezone.utc)
    assert is_schedule_due("@once", None, now=now) is True
    assert is_schedule_due("@once", datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc), now=now) is False
    assert is_schedule_due("*/5 * * * *", datetime(2026, 11, 27, 9, 59, tzinfo=timezone.utc), now=now) is True
    assert is_schedule_due("*/5 * * * *", datetime(2026, 11, 27, 10, 5, tzinfo=timezone.utc), now=now) is False


def test_airflow_client_reports_unavailable_cleanly() -> None:
    client = AirflowClient(Settings(airflow_base_url="http://127.0.0.1:59999", airflow_request_timeout_seconds=1))
    health = client.health()
    assert health.available is False
    assert "unavailable" in health.message.lower()
    with pytest.raises(PipelineError) as exc:
        client.trigger_dag("data_quality_pipeline", "run-1", {})
    assert exc.value.code == "airflow_unavailable"

