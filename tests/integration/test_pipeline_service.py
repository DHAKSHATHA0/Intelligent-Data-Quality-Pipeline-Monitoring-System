"""Integration tests for pipeline execution, idempotency, failures, sync, and RBAC."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import (
    Notification,
    PipelineBusinessStatus,
    PipelineRun,
    TaskStatus,
    UserRole,
)
from backend.ingestion.storage import LocalDatasetStorage
from backend.pipelines.scheduler_dispatch import dispatch_due_scheduled_pipelines
from backend.pipelines.task_runner import PIPELINE_TASK_ORDER, run_pipeline_stage
from backend.services.auth_service import create_user
from backend.services.dataset_service import get_dataset, upload_dataset
from backend.services.errors import PermissionDenied, PipelineError
from backend.services.pipeline_service import (
    create_pipeline,
    get_pipeline_run,
    list_pipeline_runs,
    sync_pipeline_run_status,
    trigger_pipeline_run,
    update_pipeline,
)


class _FakeLocalAirflowClient:
    """Test double simulating Airflow REST submission and task status responses."""

    def __init__(self) -> None:
        self.triggered: list[tuple[str, str, dict]] = []
        self.dag_state = "running"
        self.task_states: list[dict] = []

    def trigger_dag(self, dag_id: str, dag_run_id: str, conf: dict) -> dict:
        self.triggered.append((dag_id, dag_run_id, conf))
        return {"dag_id": dag_id, "dag_run_id": dag_run_id, "state": "queued"}

    def get_dag_run(self, dag_id: str, dag_run_id: str) -> dict:
        return {"dag_id": dag_id, "dag_run_id": dag_run_id, "state": self.dag_state}

    def list_task_instances(self, dag_id: str, dag_run_id: str) -> list[dict]:
        return list(self.task_states)


def test_full_pipeline_execution_idempotency_and_cleaning_handoff(db: Session, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    from backend.core.config import get_settings

    get_settings.cache_clear()
    try:
        engineer = create_user(
            db,
            email="pipe-eng@example.com",
            username="pipeeng",
            full_name="Pipeline Engineer",
            password="forest-path-19",
            role=UserRole.DATA_ENGINEER,
        )
        storage = LocalDatasetStorage(tmp_path)
        raw_csv = (
            b"id,region,amount,order_date\n"
            b"1,North,10.0,2026-01-01\n"
            b"1,North,10.0,2026-01-01\n"
            b"2,South,25.0,2026-01-02\n"
            b"3,East,5000.0,2026-01-03\n"
        )
        ds = upload_dataset(db, engineer, filename="orders.csv", data=raw_csv, storage=storage)

        pipe = create_pipeline(
            db,
            engineer,
            name="Orders Full Workflow",
            description="Profiles, validates, cleans duplicates, analyzes, and detects anomalies.",
            dataset_id=ds.id,
            schedule="@daily",
            config={
                "enabled_stages": ["profiling", "quality", "cleaning", "analytics", "anomaly"],
                "cleaning_operations": [{"operation_type": "remove_duplicates", "config": {"keep": "first"}}],
                "retries": 1,
                "retry_delay_seconds": 10,
                "notify_on_success": True,
            },
        )

        client = _FakeLocalAirflowClient()
        queued_run = trigger_pipeline_run(db, engineer, pipe.id, airflow_client=client)
        # Never treated as succeeded on submit
        assert queued_run.business_status == PipelineBusinessStatus.QUEUED
        assert len(client.triggered) == 1

        # Duplicate overlapping run is prevented
        with pytest.raises(PipelineError) as dup_exc:
            trigger_pipeline_run(db, engineer, pipe.id, airflow_client=client)
        assert dup_exc.value.code == "duplicate_run"

        # Execute all 7 stages sequentially
        xcom_outputs = {}
        active_ver_id = None
        for task_id in PIPELINE_TASK_ORDER:
            out = run_pipeline_stage(
                db,
                pipeline_run_id=queued_run.id,
                task_id=task_id,
                active_version_id=active_ver_id,
                storage=storage,
            )
            xcom_outputs[task_id] = out
            if out.get("version_id"):
                active_ver_id = uuid.UUID(out["version_id"])

        # Cleaning created v2 and handed off version_id via compact XCom
        assert len(get_dataset(db, engineer, ds.id).versions) == 2
        assert xcom_outputs["clean_dataset"]["output_version_id"] != ""

        detail = get_pipeline_run(db, engineer, queued_run.id)
        assert detail.summary.business_status == PipelineBusinessStatus.SUCCEEDED
        assert len(detail.tasks) == 7
        assert all(t.status == TaskStatus.SUCCESS for t in detail.tasks)
        assert detail.summary.summary_json["profiling_snapshot_id"]
        assert detail.summary.summary_json["cleaning_run_id"]
        assert detail.summary.summary_json["analytics_run_id"]
        assert detail.summary.summary_json["anomaly_run_id"]

        # Idempotent replay does not re-execute or duplicate records
        replay = run_pipeline_stage(db, pipeline_run_id=queued_run.id, task_id="profile_dataset", storage=storage)
        assert replay["idempotent_replay"] is True

        # Original uploaded file remains untouched
        assert storage.get_bytes(ds.storage_key) == raw_csv
        assert db.scalar(select(Notification).where(Notification.user_id == engineer.id)) is not None
    finally:
        get_settings.cache_clear()


def test_partial_failure_airflow_sync_schedule_pause_and_rbac(db: Session, tmp_path) -> None:
    admin = create_user(
        db,
        email="p-admin@example.com",
        username="padmin",
        full_name="P Admin",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    analyst = create_user(
        db,
        email="p-analyst@example.com",
        username="panalyst",
        full_name="P Analyst",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    storage = LocalDatasetStorage(tmp_path)
    ds = upload_dataset(db, admin, filename="items.csv", data=b"id,val\n1,10\n2,20\n", storage=storage)

    # Analyst cannot create pipelines
    with pytest.raises(PermissionDenied):
        create_pipeline(db, analyst, name="Forbidden", description="x", dataset_id=ds.id)

    pipe = create_pipeline(
        db,
        admin,
        name="Partial Failure Test",
        description="Tests upstream preservation on downstream failure.",
        dataset_id=ds.id,
        schedule="*/5 * * * *",
        config={
            "enabled_stages": ["profiling", "cleaning"],
            "cleaning_operations": [
                {"operation_type": "convert_types", "config": {"columns": ["val"], "target_type": "integer", "on_error": "fail"}}
            ],
            "notify_on_failure": True,
        },
    )

    # Pause blocks trigger, resume allows trigger
    update_pipeline(db, admin, pipe.id, is_paused=True)
    client = _FakeLocalAirflowClient()
    with pytest.raises(PipelineError) as paused_exc:
        trigger_pipeline_run(db, admin, pipe.id, airflow_client=client)
    assert paused_exc.value.code == "pipeline_paused"

    update_pipeline(db, admin, pipe.id, is_paused=False)
    due_ids = dispatch_due_scheduled_pipelines(db, now=datetime.now(timezone.utc), airflow_client=client)
    assert len(due_ids) == 1
    run_id = uuid.UUID(due_ids[0])

    # Sync Airflow task state
    client.dag_state = "running"
    client.task_states = [{"task_id": "validate_dataset_reference", "state": "running", "try_number": 1}]
    synced = sync_pipeline_run_status(db, admin, run_id, airflow_client=client)
    assert synced.summary.business_status == PipelineBusinessStatus.RUNNING

    # Run reference + profiling cleanly
    run_pipeline_stage(db, pipeline_run_id=run_id, task_id="validate_dataset_reference", storage=storage)
    run_pipeline_stage(db, pipeline_run_id=run_id, task_id="profile_dataset", storage=storage)

    # Inject a failing cleaning step by swapping file to non-integer after profiling? Instead pass invalid col via run config
    run_row = db.get(PipelineRun, run_id)
    run_row.config_json = {
        **run_row.config_json,
        "cleaning_operations": [
            {"operation_type": "convert_types", "config": {"columns": ["missing_col"], "target_type": "integer", "on_error": "fail"}}
        ],
    }
    db.commit()

    with pytest.raises(Exception):
        run_pipeline_stage(db, pipeline_run_id=run_id, task_id="clean_dataset", storage=storage)

    failed_detail = get_pipeline_run(db, admin, run_id)
    assert failed_detail.summary.business_status == PipelineBusinessStatus.PARTIAL
    assert failed_detail.summary.summary_json.get("profiling_snapshot_id") is not None
    assert "missing_col" in (failed_detail.summary.error_message or "")

    # Analyst without dataset grant cannot view run
    with pytest.raises(PermissionDenied):
        list_pipeline_runs(db, analyst, dataset_id=ds.id)
    with pytest.raises(PermissionDenied):
        get_pipeline_run(db, analyst, run_id)

