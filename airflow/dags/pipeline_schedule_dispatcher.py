"""Airflow dispatcher DAG that triggers user-configured scheduled pipelines."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator

_IDQ_PYTHON = os.environ.get("IDQ_PYTHON_BIN", "/opt/idq-venv/bin/python")
if not Path(_IDQ_PYTHON).exists():
    _IDQ_PYTHON = sys.executable


def _dispatch_due_pipelines() -> list[str]:
    code = (
        "import json; "
        "from backend.database.session import session_scope; "
        "from backend.pipelines.scheduler_dispatch import dispatch_due_scheduled_pipelines; "
        "with session_scope() as s: "
        "print(json.dumps(dispatch_due_scheduled_pipelines(s)))"
    )
    proc = subprocess.run(
        [_IDQ_PYTHON, "-c", code],
        cwd=os.environ.get("IDQ_WORKDIR", "/app"),
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return [line for line in proc.stdout.splitlines() if line.strip()]


with DAG(
    dag_id="pipeline_schedule_dispatcher",
    description="Evaluates active user-configured cron schedules and triggers data_quality_pipeline runs.",
    default_args={
        "owner": "idq",
        "retries": 0,
        "execution_timeout": timedelta(minutes=2),
    },
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    schedule="*/5 * * * *",
    catchup=False,
    max_active_runs=1,
    tags=["idq", "scheduler"],
) as dag:
    PythonOperator(
        task_id="dispatch_due_pipelines",
        python_callable=_dispatch_due_pipelines,
    )

