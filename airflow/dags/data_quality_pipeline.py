"""Main Apache Airflow DAG orchestrating IDQ stages via isolated service invocations.

XCom stores compact UUIDs and status metadata only; datasets stay in external storage.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.utils.trigger_rule import TriggerRule

_IDQ_PYTHON = os.environ.get("IDQ_PYTHON_BIN", "/opt/idq-venv/bin/python")
if not Path(_IDQ_PYTHON).exists():
    _IDQ_PYTHON = sys.executable


def _run_stage(task_id: str, **context: Any) -> dict[str, Any]:
    dag_run = context["dag_run"]
    ti = context["ti"]
    conf = dict(dag_run.conf or {})
    run_id = conf.get("pipeline_run_id")
    if not run_id:
        raise ValueError("dag_run.conf['pipeline_run_id'] is required.")

    timeout_sec = int(conf.get("execution_timeout_seconds", 600))
    version_id = conf.get("version_id")

    # Resolve latest active version from upstream XCom (e.g. if clean_dataset produced a new version)
    for upstream_id in ("clean_dataset", "validate_dataset_reference"):
        upstream_meta = ti.xcom_pull(task_ids=upstream_id)
        if isinstance(upstream_meta, dict) and upstream_meta.get("version_id"):
            version_id = upstream_meta["version_id"]
            if upstream_id == "clean_dataset":
                break

    cmd = [
        _IDQ_PYTHON,
        "-m",
        "backend.pipelines.task_runner",
        "--run-id",
        str(run_id),
        "--task",
        task_id,
        "--try-number",
        str(ti.try_number),
    ]
    if version_id:
        cmd.extend(["--version-id", str(version_id)])

    proc = subprocess.run(
        cmd,
        cwd=os.environ.get("IDQ_WORKDIR", "/app"),
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout or "Task runner exited non-zero.")[-1200:]
        raise RuntimeError(f"Task '{task_id}' failed (exit={proc.returncode}): {err_tail}")

    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return {"pipeline_run_id": str(run_id), "task_id": task_id, "status": "success"}
    return dict(json.loads(lines[-1]))


def _on_failure_callback(context: dict[str, Any]) -> None:
    dag_run = context.get("dag_run")
    ti = context.get("ti")
    exc = context.get("exception")
    conf = dict((dag_run.conf if dag_run else {}) or {})
    run_id = conf.get("pipeline_run_id")
    if not run_id or ti is None:
        return
    code = (
        "import uuid; "
        "from backend.database.session import session_scope; "
        "from backend.pipelines.task_runner import record_task_failure; "
        f"msg = {repr(str(exc or 'Airflow task failure')[:1000])}; "
        "with session_scope() as s: "
        f"record_task_failure(s, pipeline_run_id=uuid.UUID('{run_id}'), task_id='{ti.task_id}', try_number={int(ti.try_number)}, error_message=msg)"
    )
    subprocess.run(
        [_IDQ_PYTHON, "-c", code],
        cwd=os.environ.get("IDQ_WORKDIR", "/app"),
        check=False,
        timeout=30,
    )


default_args = {
    "owner": "idq",
    "depends_on_past": False,
    "retries": 1,
    "retry_delay": timedelta(seconds=30),
    "execution_timeout": timedelta(minutes=10),
    "on_failure_callback": _on_failure_callback,
}

with DAG(
    dag_id="data_quality_pipeline",
    description="Orchestrates IDQ validation, profiling, quality checks, cleaning, analytics, and anomaly detection.",
    default_args=default_args,
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    schedule=None,
    catchup=False,
    max_active_runs=4,
    tags=["idq", "data-quality"],
) as dag:
    t_ingest = PythonOperator(
        task_id="validate_dataset_reference",
        python_callable=_run_stage,
        op_kwargs={"task_id": "validate_dataset_reference"},
    )
    t_profile = PythonOperator(
        task_id="profile_dataset",
        python_callable=_run_stage,
        op_kwargs={"task_id": "profile_dataset"},
    )
    t_validate = PythonOperator(
        task_id="validate_dataset",
        python_callable=_run_stage,
        op_kwargs={"task_id": "validate_dataset"},
    )
    t_clean = PythonOperator(
        task_id="clean_dataset",
        python_callable=_run_stage,
        op_kwargs={"task_id": "clean_dataset"},
    )
    t_analytics = PythonOperator(
        task_id="run_analytics",
        python_callable=_run_stage,
        op_kwargs={"task_id": "run_analytics"},
    )
    t_anomalies = PythonOperator(
        task_id="detect_anomalies",
        python_callable=_run_stage,
        op_kwargs={"task_id": "detect_anomalies"},
    )
    t_finalize = PythonOperator(
        task_id="finalize_pipeline_run",
        python_callable=_run_stage,
        op_kwargs={"task_id": "finalize_pipeline_run"},
        trigger_rule=TriggerRule.ALL_DONE,
    )

    t_ingest >> t_profile >> t_validate >> t_clean >> t_analytics >> t_anomalies >> t_finalize

