"""Integration tests for Prometheus /metrics HTTP scraping against idq_test."""

from __future__ import annotations

import shutil
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
import requests
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from backend.core.config import Settings
from backend.database.models import (
    Anomaly,
    AnomalyMethod,
    AnomalyRun,
    AnomalySeverity,
    CleaningRun,
    Dataset,
    DatasetStatus,
    DatasetVersion,
    LoginAttempt,
    PipelineBusinessStatus,
    PipelineRun,
    PipelineTaskRun,
    RunStatus,
    TaskStatus,
    UserRole,
    ValidationRun,
)
from backend.database.schema import EXPECTED_TABLES
from backend.ingestion.storage import LocalDatasetStorage
from backend.monitoring.collector import IdqMetricsCollector, build_metrics_registry
from backend.monitoring.exporter import start_exporter_server
from backend.pipelines.airflow_client import AirflowClient
from backend.services.auth_service import create_user
from backend.services.dataset_service import upload_dataset
from backend.services.pipeline_service import create_pipeline, update_pipeline


def _make_test_session_factory(db: Session):
    factory = sessionmaker(bind=db.get_bind(), expire_on_commit=False)

    @contextmanager
    def _ctx():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    return _ctx


@contextmanager
def _running_exporter(db: Session, settings: Settings):
    collector = IdqMetricsCollector(
        session_factory=_make_test_session_factory(db),
        airflow_client_factory=lambda: AirflowClient(settings),
        settings_provider=lambda: settings,
    )
    registry = build_metrics_registry(collector=collector, include_runtime_collectors=False)
    server, thread = start_exporter_server(host="127.0.0.1", port=0, registry=registry)
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _scrape(base_url: str) -> tuple[str, dict[str, object]]:
    resp = requests.get(f"{base_url}/metrics", timeout=5)
    assert resp.status_code == 200
    assert "text/plain" in resp.headers.get("Content-Type", "")
    families = {fam.name: fam for fam in text_string_to_metric_families(resp.text)}
    return resp.text, families


def _val(families: dict[str, object], family: str, sample_name: str | None = None, **labels: str) -> float:
    fam = families[family]
    target = sample_name or family
    for sample in fam.samples:
        if sample.name != target:
            continue
        if all(sample.labels.get(k) == v for k, v in labels.items()):
            return float(sample.value)
    raise AssertionError(f"Missing sample {target} labels={labels} in {fam.samples}")


def test_http_metrics_match_persisted_database_state_and_live_updates(db: Session, tmp_path) -> None:
    engineer = create_user(
        db,
        email="mon-int-eng@example.com",
        username="moninteng",
        full_name="Monitoring Integration Engineer",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)

    csv_bytes = b"id,region,amount\n1,North,100.0\n2,South,250.0\n"
    json_bytes = b'[{"id": 1, "val": 5.0}, {"id": 2, "val": 6.0}]'
    ds1 = upload_dataset(db, engineer, filename="orders.csv", data=csv_bytes, dataset_name="Orders CSV", storage=storage)
    ds2 = upload_dataset(db, engineer, filename="events.json", data=json_bytes, dataset_name="Events JSON", storage=storage)

    ds1_row = db.get(Dataset, ds1.id)
    ds2_row = db.get(Dataset, ds2.id)
    assert ds1_row is not None and ds2_row is not None
    ds1_row.status = DatasetStatus.VALIDATED
    ds2_row.status = DatasetStatus.CLEANED

    v1 = db.scalar(select(DatasetVersion.id).where(DatasetVersion.dataset_id == ds1.id))
    v2 = db.scalar(select(DatasetVersion.id).where(DatasetVersion.dataset_id == ds2.id))
    assert v1 is not None and v2 is not None
    db.commit()

    p_active = create_pipeline(
        db,
        engineer,
        name="Active Pipeline",
        description="Runs active checks",
        dataset_id=ds1.id,
        schedule="@daily",
        config={"enabled_stages": ["profiling", "quality", "cleaning", "analytics", "anomaly"]},
    )
    p_paused = create_pipeline(
        db,
        engineer,
        name="Paused Pipeline",
        description="Paused workflow",
        dataset_id=ds2.id,
        schedule=None,
    )
    update_pipeline(db, engineer, p_paused.id, is_paused=True)

    p_disabled = create_pipeline(
        db,
        engineer,
        name="Disabled Pipeline",
        description="Disabled workflow",
        dataset_id=ds2.id,
        schedule=None,
    )
    update_pipeline(db, engineer, p_disabled.id, is_active=False)

    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    run_ok = PipelineRun(
        id=uuid.uuid4(),
        pipeline_id=p_active.id,
        dataset_id=ds1.id,
        version_id=v1,
        airflow_dag_id="data_quality_pipeline",
        airflow_dag_run_id="idq_int_ok",
        business_status=PipelineBusinessStatus.SUCCEEDED,
        triggered_by=engineer.id,
        started_at=t0,
        finished_at=t0 + timedelta(seconds=25),
    )
    run_fail = PipelineRun(
        id=uuid.uuid4(),
        pipeline_id=p_active.id,
        dataset_id=ds1.id,
        version_id=v1,
        airflow_dag_id="data_quality_pipeline",
        airflow_dag_run_id="idq_int_fail",
        business_status=PipelineBusinessStatus.FAILED,
        triggered_by=engineer.id,
        started_at=t0 + timedelta(minutes=1),
        finished_at=t0 + timedelta(minutes=1, seconds=10),
    )
    run_running = PipelineRun(
        id=uuid.uuid4(),
        pipeline_id=p_active.id,
        dataset_id=ds2.id,
        version_id=v2,
        airflow_dag_id="data_quality_pipeline",
        airflow_dag_run_id="idq_int_running",
        business_status=PipelineBusinessStatus.RUNNING,
        triggered_by=engineer.id,
        started_at=t0 + timedelta(minutes=2),
    )
    db.add_all([run_ok, run_fail, run_running])
    db.flush()

    db.add_all(
        [
            PipelineTaskRun(
                pipeline_run_id=run_ok.id,
                task_id="validate_dataset_reference",
                status=TaskStatus.SUCCESS,
                try_number=1,
            ),
            PipelineTaskRun(
                pipeline_run_id=run_ok.id,
                task_id="profile_dataset",
                status=TaskStatus.SUCCESS,
                try_number=2,  # Retry succeeded
            ),
            PipelineTaskRun(
                pipeline_run_id=run_fail.id,
                task_id="clean_dataset",
                status=TaskStatus.FAILED,
                try_number=1,
            ),
            PipelineTaskRun(
                pipeline_run_id=run_running.id,
                task_id="validate_dataset",
                status=TaskStatus.UP_FOR_RETRY,
                try_number=2,
            ),
        ]
    )

    # Validation: ds1 has an older lower score (70) and newer score (90); ds2 has 60 -> avg=(90+60)/2=75, min=60
    db.add_all(
        [
            ValidationRun(
                dataset_id=ds1.id,
                version_id=v1,
                pipeline_run_id=run_fail.id,
                created_by=engineer.id,
                status=RunStatus.SUCCEEDED,
                quality_score=70.0,
                has_critical_failure=True,
                passed_count=3,
                failed_count=2,
                warning_count=1,
                created_at=t0,
            ),
            ValidationRun(
                dataset_id=ds1.id,
                version_id=v1,
                pipeline_run_id=run_ok.id,
                created_by=engineer.id,
                status=RunStatus.SUCCEEDED,
                quality_score=90.0,
                has_critical_failure=False,
                passed_count=5,
                failed_count=0,
                warning_count=1,
                created_at=t0 + timedelta(minutes=5),
            ),
            ValidationRun(
                dataset_id=ds2.id,
                version_id=v2,
                created_by=engineer.id,
                status=RunStatus.SUCCEEDED,
                quality_score=60.0,
                has_critical_failure=False,
                passed_count=2,
                failed_count=1,
                warning_count=0,
                created_at=t0 + timedelta(minutes=6),
            ),
        ]
    )

    db.add_all(
        [
            CleaningRun(
                dataset_id=ds1.id,
                source_version_id=v1,
                pipeline_run_id=run_ok.id,
                created_by=engineer.id,
                status=RunStatus.SUCCEEDED,
                approved=True,
                rows_in=100,
                rows_out=95,
                rows_modified=12,
                rows_removed=5,
            ),
            CleaningRun(
                dataset_id=ds2.id,
                source_version_id=v2,
                created_by=engineer.id,
                status=RunStatus.FAILED,
                approved=True,
                rows_in=50,
                rows_out=50,
                rows_modified=0,
                rows_removed=0,
            ),
        ]
    )

    anom_run = AnomalyRun(
        dataset_id=ds1.id,
        version_id=v1,
        pipeline_run_id=run_ok.id,
        created_by=engineer.id,
        status=RunStatus.SUCCEEDED,
        anomaly_count=3,
    )
    db.add(anom_run)
    db.flush()
    db.add_all(
        [
            Anomaly(
                anomaly_run_id=anom_run.id,
                dataset_id=ds1.id,
                method=AnomalyMethod.ZSCORE,
                severity=AnomalySeverity.HIGH,
                explanation="High outlier 1",
            ),
            Anomaly(
                anomaly_run_id=anom_run.id,
                dataset_id=ds1.id,
                method=AnomalyMethod.ZSCORE,
                severity=AnomalySeverity.HIGH,
                explanation="High outlier 2",
            ),
            Anomaly(
                anomaly_run_id=anom_run.id,
                dataset_id=ds1.id,
                method=AnomalyMethod.ISOLATION_FOREST,
                severity=AnomalySeverity.CRITICAL,
                explanation="Multivariate critical outlier",
            ),
        ]
    )
    db.add_all(
        [
            LoginAttempt(email=engineer.email, succeeded=True),
            LoginAttempt(email=engineer.email, succeeded=True),
            LoginAttempt(email=engineer.email, succeeded=False),
        ]
    )
    db.commit()

    settings = Settings(
        app_env="development",
        storage_local_path=str(tmp_path),
        airflow_base_url="http://127.0.0.1:59996",
        airflow_request_timeout_seconds=1,
    )

    with _running_exporter(db, settings) as base_url:
        health_resp = requests.get(f"{base_url}/health", timeout=5)
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"

        raw_text, fams = _scrape(base_url)

        # No PII / credentials in HTTP exposition
        assert engineer.email not in raw_text
        assert "forest-path-19" not in raw_text

        # PostgreSQL & pgvector health
        assert _val(fams, "idq_postgres_up") == 1.0
        assert _val(fams, "idq_pgvector_up") == 1.0
        assert _val(fams, "idq_postgres_expected_tables_present") == float(len(EXPECTED_TABLES))
        assert _val(fams, "idq_postgres_expected_tables_missing") == 0.0

        # Airflow unavailable fallback
        assert _val(fams, "idq_airflow_up") == 0.0
        assert _val(fams, "idq_airflow_scheduler_up") == 0.0
        assert _val(fams, "idq_airflow_metadatabase_up") == 0.0

        # Storage capacity matches host path
        disk = shutil.disk_usage(tmp_path)
        assert _val(fams, "idq_storage_total_bytes") == float(disk.total)
        assert 0.0 < _val(fams, "idq_storage_free_bytes") <= float(disk.total)
        assert _val(fams, "idq_storage_used_bytes") > 0.0

        # Pipelines & run counts (1 seeded system pipeline + p_active = 2 active)
        assert _val(fams, "idq_pipelines_configured", state="active") == 2.0
        assert _val(fams, "idq_pipelines_configured", state="paused") == 1.0
        assert _val(fams, "idq_pipelines_configured", state="disabled") == 1.0
        assert _val(fams, "idq_pipeline_runs", "idq_pipeline_runs_total", status="succeeded") == 1.0
        assert _val(fams, "idq_pipeline_runs", "idq_pipeline_runs_total", status="failed") == 1.0
        assert _val(fams, "idq_pipeline_runs", "idq_pipeline_runs_total", status="running") == 1.0
        assert _val(fams, "idq_pipeline_runs_in_progress") == 1.0
        assert _val(fams, "idq_pipeline_last_success_timestamp_seconds") == pytest.approx(
            (t0 + timedelta(seconds=25)).timestamp()
        )

        # Execution duration histogram
        assert _val(
            fams,
            "idq_pipeline_run_duration_seconds",
            "idq_pipeline_run_duration_seconds_count",
            status="succeeded",
        ) == 1.0
        assert _val(
            fams,
            "idq_pipeline_run_duration_seconds",
            "idq_pipeline_run_duration_seconds_sum",
            status="succeeded",
        ) == pytest.approx(25.0)
        assert _val(
            fams,
            "idq_pipeline_run_duration_seconds",
            "idq_pipeline_run_duration_seconds_sum",
            status="failed",
        ) == pytest.approx(10.0)

        # Task counts & retries
        assert _val(
            fams,
            "idq_pipeline_task_runs",
            "idq_pipeline_task_runs_total",
            task_id="validate_dataset_reference",
            status="success",
        ) == 1.0
        assert _val(
            fams, "idq_pipeline_task_runs", "idq_pipeline_task_runs_total", task_id="clean_dataset", status="failed"
        ) == 1.0
        assert _val(
            fams, "idq_pipeline_task_retries", "idq_pipeline_task_retries_total", task_id="profile_dataset"
        ) == 1.0
        assert _val(
            fams, "idq_pipeline_task_retries", "idq_pipeline_task_retries_total", task_id="validate_dataset"
        ) == 1.0

        # Datasets & bytes
        assert _val(fams, "idq_datasets_total", file_format="csv", status="validated") == 1.0
        assert _val(fams, "idq_datasets_total", file_format="json", status="cleaned") == 1.0
        assert _val(fams, "idq_dataset_bytes_total") == float(len(csv_bytes) + len(json_bytes))
        assert _val(fams, "idq_dataset_versions_total", kind="original") == 2.0

        # Validation scores & check outcomes
        assert _val(fams, "idq_validation_runs", "idq_validation_runs_total", status="succeeded") == 3.0
        assert _val(fams, "idq_validation_critical_failures", "idq_validation_critical_failures_total") == 1.0
        assert _val(fams, "idq_validation_checks", "idq_validation_checks_total", outcome="passed") == 10.0
        assert _val(fams, "idq_validation_checks", "idq_validation_checks_total", outcome="failed") == 3.0
        assert _val(fams, "idq_validation_checks", "idq_validation_checks_total", outcome="warning") == 2.0
        assert _val(fams, "idq_validation_scored_datasets") == 2.0
        assert _val(fams, "idq_validation_quality_score_avg") == pytest.approx(75.0)
        assert _val(fams, "idq_validation_quality_score_min") == pytest.approx(60.0)

        # Cleaning
        assert _val(fams, "idq_cleaning_runs", "idq_cleaning_runs_total", status="succeeded") == 1.0
        assert _val(fams, "idq_cleaning_runs", "idq_cleaning_runs_total", status="failed") == 1.0
        assert _val(fams, "idq_cleaning_rows_modified", "idq_cleaning_rows_modified_total") == 12.0
        assert _val(fams, "idq_cleaning_rows_removed", "idq_cleaning_rows_removed_total") == 5.0

        # Anomalies
        assert _val(fams, "idq_anomaly_runs", "idq_anomaly_runs_total", status="succeeded") == 1.0
        assert _val(
            fams, "idq_anomalies_detected", "idq_anomalies_detected_total", severity="high", method="zscore"
        ) == 2.0
        assert _val(
            fams,
            "idq_anomalies_detected",
            "idq_anomalies_detected_total",
            severity="critical",
            method="isolation_forest",
        ) == 1.0

        # Login attempts
        assert _val(fams, "idq_auth_login_attempts", "idq_auth_login_attempts_total", outcome="succeeded") == 2.0
        assert _val(fams, "idq_auth_login_attempts", "idq_auth_login_attempts_total", outcome="failed") == 1.0

        # Live transition test: finish run_running -> SUCCEEDED and scrape again without restarting exporter
        run_running_db = db.get(PipelineRun, run_running.id)
        assert run_running_db is not None
        run_running_db.business_status = PipelineBusinessStatus.SUCCEEDED
        run_running_db.finished_at = t0 + timedelta(minutes=2, seconds=40)
        db.commit()

        _, fams2 = _scrape(base_url)
        assert _val(fams2, "idq_pipeline_runs", "idq_pipeline_runs_total", status="succeeded") == 2.0
        assert _val(fams2, "idq_pipeline_runs_in_progress") == 0.0
        assert _val(
            fams2,
            "idq_pipeline_run_duration_seconds",
            "idq_pipeline_run_duration_seconds_count",
            status="succeeded",
        ) == 2.0
        assert _val(
            fams2,
            "idq_pipeline_run_duration_seconds",
            "idq_pipeline_run_duration_seconds_sum",
            status="succeeded",
        ) == pytest.approx(65.0)
