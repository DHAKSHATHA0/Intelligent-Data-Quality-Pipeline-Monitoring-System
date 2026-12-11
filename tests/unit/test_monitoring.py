"""Tests for the Phase 9 Prometheus collector and HTTP exporter."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import json
from pathlib import Path
from ruamel.yaml import YAML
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
from backend.ingestion.storage import LocalDatasetStorage
from backend.monitoring.collector import IdqMetricsCollector, build_metrics_registry
from backend.monitoring.exporter import start_exporter_server
from backend.pipelines.airflow_client import AirflowClient, AirflowHealth
from backend.services.auth_service import create_user
from backend.services.dataset_service import upload_dataset
from backend.services.pipeline_service import create_pipeline


def _session_factory_for(db: Session):
    bind = db.get_bind()
    factory = sessionmaker(bind=bind, expire_on_commit=False)

    @contextmanager
    def _ctx():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    return _ctx


def _parsed_families(text_payload: str) -> dict[str, object]:
    return {fam.name: fam for fam in text_string_to_metric_families(text_payload)}


def _sample_value(families: dict[str, object], family_name: str, sample_name: str | None = None, **labels: str) -> float:
    fam = families[family_name]
    target_name = sample_name or family_name
    for sample in fam.samples:
        if sample.name != target_name:
            continue
        if all(sample.labels.get(k) == v for k, v in labels.items()):
            return float(sample.value)
    raise AssertionError(f"Sample {target_name} with labels {labels} not found in {fam.samples}")


class _HealthyAirflowClient:
    def health(self) -> AirflowHealth:
        return AirflowHealth(
            available=True,
            scheduler_status="healthy",
            metadatabase_status="healthy",
            message="Airflow is healthy.",
        )


def test_collector_metrics_types_and_values_against_real_db(db: Session, tmp_path) -> None:
    user = create_user(
        db,
        email="metrics-eng@example.com",
        username="metricseng",
        full_name="Metrics Engineer",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)
    payload = b"id,amount\n1,10.5\n2,20.0\n"
    ds = upload_dataset(db, user, filename="sales.csv", data=payload, dataset_name="Metrics Sales", storage=storage)
    ds_row = db.get(Dataset, ds.id)
    assert ds_row is not None
    ds_row.status = DatasetStatus.VALIDATED
    version_id = db.scalar(select(DatasetVersion.id).where(DatasetVersion.dataset_id == ds.id))
    assert version_id is not None
    db.commit()

    pipe = create_pipeline(
        db,
        user,
        name="Metrics Pipeline",
        description="Test metrics collection",
        dataset_id=ds.id,
        schedule="@daily",
        config={"enabled_stages": ["profiling", "quality", "cleaning", "analytics", "anomaly"]},
    )

    now = datetime.now(timezone.utc)
    run_ok = PipelineRun(
        id=uuid.uuid4(),
        pipeline_id=pipe.id,
        dataset_id=ds.id,
        version_id=version_id,
        airflow_dag_id="data_quality_pipeline",
        airflow_dag_run_id="idq_metrics_ok_1",
        business_status=PipelineBusinessStatus.SUCCEEDED,
        triggered_by=user.id,
        started_at=now - timedelta(seconds=12),
        finished_at=now,
    )
    run_fail = PipelineRun(
        id=uuid.uuid4(),
        pipeline_id=pipe.id,
        dataset_id=ds.id,
        version_id=version_id,
        airflow_dag_id="data_quality_pipeline",
        airflow_dag_run_id="idq_metrics_fail_1",
        business_status=PipelineBusinessStatus.FAILED,
        triggered_by=user.id,
        started_at=now - timedelta(seconds=6),
        finished_at=now - timedelta(seconds=2),
    )
    run_queued = PipelineRun(
        id=uuid.uuid4(),
        pipeline_id=pipe.id,
        dataset_id=ds.id,
        version_id=version_id,
        business_status=PipelineBusinessStatus.QUEUED,
        triggered_by=user.id,
    )
    db.add_all([run_ok, run_fail, run_queued])
    db.flush()

    db.add_all(
        [
            PipelineTaskRun(pipeline_run_id=run_ok.id, task_id="profile_dataset", status=TaskStatus.SUCCESS, try_number=1),
            PipelineTaskRun(pipeline_run_id=run_ok.id, task_id="validate_dataset", status=TaskStatus.SUCCESS, try_number=2),
            PipelineTaskRun(pipeline_run_id=run_fail.id, task_id="clean_dataset", status=TaskStatus.FAILED, try_number=1),
        ]
    )
    db.add(
        ValidationRun(
            dataset_id=ds.id,
            version_id=version_id,
            pipeline_run_id=run_ok.id,
            created_by=user.id,
            status=RunStatus.SUCCEEDED,
            quality_score=87.5,
            has_critical_failure=True,
            passed_count=4,
            failed_count=1,
            warning_count=2,
            skipped_count=0,
            unavailable_count=0,
        )
    )
    db.add(
        CleaningRun(
            dataset_id=ds.id,
            source_version_id=version_id,
            pipeline_run_id=run_ok.id,
            created_by=user.id,
            status=RunStatus.SUCCEEDED,
            approved=True,
            rows_in=10,
            rows_out=8,
            rows_modified=3,
            rows_removed=2,
        )
    )
    anom_run = AnomalyRun(
        dataset_id=ds.id,
        version_id=version_id,
        pipeline_run_id=run_ok.id,
        created_by=user.id,
        status=RunStatus.SUCCEEDED,
        anomaly_count=2,
    )
    db.add(anom_run)
    db.flush()
    db.add_all(
        [
            Anomaly(
                anomaly_run_id=anom_run.id,
                dataset_id=ds.id,
                method=AnomalyMethod.ZSCORE,
                severity=AnomalySeverity.HIGH,
                explanation="High spike",
            ),
            Anomaly(
                anomaly_run_id=anom_run.id,
                dataset_id=ds.id,
                method=AnomalyMethod.ISOLATION_FOREST,
                severity=AnomalySeverity.CRITICAL,
                explanation="Critical multivariate outlier",
            ),
        ]
    )
    db.add_all(
        [
            LoginAttempt(email=user.email, succeeded=True),
            LoginAttempt(email=user.email, succeeded=False),
        ]
    )
    db.commit()

    settings = Settings(app_env="development", storage_local_path=str(tmp_path))
    collector = IdqMetricsCollector(
        session_factory=_session_factory_for(db),
        airflow_client_factory=_HealthyAirflowClient,
        settings_provider=lambda: settings,
    )
    registry = build_metrics_registry(collector=collector, include_runtime_collectors=False)

    from prometheus_client import generate_latest

    text_out = generate_latest(registry).decode("utf-8")
    # Never expose sensitive data or user emails in metrics output
    assert "metrics-eng@example.com" not in text_out
    assert "forest-path-19" not in text_out

    families = _parsed_families(text_out)
    assert families["idq_postgres_up"].type == "gauge"
    assert _sample_value(families, "idq_postgres_up") == 1.0
    assert _sample_value(families, "idq_pgvector_up") == 1.0
    assert _sample_value(families, "idq_airflow_up") == 1.0
    assert _sample_value(families, "idq_airflow_scheduler_up") == 1.0
    assert _sample_value(families, "idq_airflow_metadatabase_up") == 1.0

    # Pipelines: seeded system pipeline + Metrics Pipeline = 2 active
    assert families["idq_pipelines_configured"].type == "gauge"
    assert _sample_value(families, "idq_pipelines_configured", state="active") == 2.0

    assert families["idq_pipeline_runs"].type == "counter"
    assert _sample_value(families, "idq_pipeline_runs", "idq_pipeline_runs_total", status="succeeded") == 1.0
    assert _sample_value(families, "idq_pipeline_runs", "idq_pipeline_runs_total", status="failed") == 1.0
    assert _sample_value(families, "idq_pipeline_runs", "idq_pipeline_runs_total", status="queued") == 1.0
    assert _sample_value(families, "idq_pipeline_runs_in_progress") == 1.0

    assert families["idq_pipeline_run_duration_seconds"].type == "histogram"
    assert _sample_value(
        families,
        "idq_pipeline_run_duration_seconds",
        "idq_pipeline_run_duration_seconds_count",
        status="succeeded",
    ) == 1.0
    assert _sample_value(
        families,
        "idq_pipeline_run_duration_seconds",
        "idq_pipeline_run_duration_seconds_sum",
        status="succeeded",
    ) == pytest.approx(12.0, abs=0.5)

    assert _sample_value(
        families, "idq_pipeline_task_runs", "idq_pipeline_task_runs_total", task_id="profile_dataset", status="success"
    ) == 1.0
    assert _sample_value(
        families, "idq_pipeline_task_runs", "idq_pipeline_task_runs_total", task_id="clean_dataset", status="failed"
    ) == 1.0
    assert _sample_value(
        families, "idq_pipeline_task_retries", "idq_pipeline_task_retries_total", task_id="validate_dataset"
    ) == 1.0

    assert _sample_value(families, "idq_datasets_total", file_format="csv", status="validated") == 1.0
    assert _sample_value(families, "idq_dataset_bytes_total") == float(len(payload))
    assert _sample_value(families, "idq_validation_quality_score_avg") == pytest.approx(87.5)
    assert _sample_value(families, "idq_validation_critical_failures", "idq_validation_critical_failures_total") == 1.0
    assert _sample_value(families, "idq_validation_checks", "idq_validation_checks_total", outcome="passed") == 4.0
    assert _sample_value(families, "idq_cleaning_rows_modified", "idq_cleaning_rows_modified_total") == 3.0
    assert _sample_value(families, "idq_cleaning_rows_removed", "idq_cleaning_rows_removed_total") == 2.0
    assert _sample_value(
        families, "idq_anomalies_detected", "idq_anomalies_detected_total", severity="high", method="zscore"
    ) == 1.0
    assert _sample_value(
        families,
        "idq_anomalies_detected",
        "idq_anomalies_detected_total",
        severity="critical",
        method="isolation_forest",
    ) == 1.0
    assert _sample_value(families, "idq_storage_total_bytes") > 0.0
    assert _sample_value(families, "idq_storage_free_bytes") > 0.0
    assert _sample_value(families, "idq_exporter_scrape_duration_seconds") >= 0.0
    assert _sample_value(
        families, "idq_exporter_collection_errors", "idq_exporter_collection_errors_total", section="pipelines"
    ) == 0.0


def test_http_metrics_and_health_endpoints(db: Session, tmp_path) -> None:
    settings = Settings(app_env="development", storage_local_path=str(tmp_path), airflow_base_url="http://127.0.0.1:59997")
    collector = IdqMetricsCollector(
        session_factory=_session_factory_for(db),
        airflow_client_factory=lambda: AirflowClient(settings),
        settings_provider=lambda: settings,
    )
    registry = build_metrics_registry(collector=collector, include_runtime_collectors=False)
    server, thread = start_exporter_server(host="127.0.0.1", port=0, registry=registry)
    try:
        port = server.server_address[1]
        health_resp = requests.get(f"http://127.0.0.1:{port}/health", timeout=5)
        assert health_resp.status_code == 200
        assert health_resp.json() == {"status": "ok", "service": "idq-metrics-exporter"}

        metrics_resp = requests.get(f"http://127.0.0.1:{port}/metrics", timeout=5)
        assert metrics_resp.status_code == 200
        assert "text/plain" in metrics_resp.headers["Content-Type"]
        families = _parsed_families(metrics_resp.text)
        assert "idq_postgres_up" in families
        assert "idq_airflow_up" in families
        assert _sample_value(families, "idq_airflow_up") == 0.0

        not_found = requests.get(f"http://127.0.0.1:{port}/unknown", timeout=5)
        assert not_found.status_code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_database_and_airflow_unavailable_handled_gracefully(tmp_path) -> None:
    @contextmanager
    def _broken_db():
        raise RuntimeError("Simulated database outage")
        yield  # pragma: no cover

    unreachable_settings = Settings(
        app_env="development",
        storage_local_path=str(tmp_path),
        airflow_base_url="http://127.0.0.1:59998",
        airflow_request_timeout_seconds=1,
    )
    collector = IdqMetricsCollector(
        session_factory=_broken_db,
        airflow_client_factory=lambda: AirflowClient(unreachable_settings),
        settings_provider=lambda: unreachable_settings,
    )
    registry = build_metrics_registry(collector=collector, include_runtime_collectors=False)

    from prometheus_client import generate_latest

    text_out = generate_latest(registry).decode("utf-8")
    families = _parsed_families(text_out)
    assert _sample_value(families, "idq_postgres_up") == 0.0
    assert _sample_value(families, "idq_pgvector_up") == 0.0
    assert _sample_value(families, "idq_airflow_up") == 0.0
    assert _sample_value(families, "idq_airflow_scheduler_up") == 0.0
    assert _sample_value(families, "idq_storage_total_bytes") > 0.0
    assert _sample_value(
        families,
        "idq_exporter_collection_errors",
        "idq_exporter_collection_errors_total",
        section="postgres_health",
    ) == 1.0


def test_single_collector_query_failure_does_not_crash_scrape(db: Session, tmp_path, monkeypatch) -> None:
    settings = Settings(app_env="development", storage_local_path=str(tmp_path))
    collector = IdqMetricsCollector(
        session_factory=_session_factory_for(db),
        airflow_client_factory=_HealthyAirflowClient,
        settings_provider=lambda: settings,
    )

    def _boom(_session):
        raise RuntimeError("Simulated pipelines query error")

    monkeypatch.setattr(collector, "_query_pipelines", _boom)
    registry = build_metrics_registry(collector=collector, include_runtime_collectors=False)

    from prometheus_client import generate_latest

    families = _parsed_families(generate_latest(registry).decode("utf-8"))
    assert _sample_value(families, "idq_postgres_up") == 1.0
    assert _sample_value(families, "idq_airflow_up") == 1.0
    assert _sample_value(families, "idq_dataset_bytes_total") == 0.0
    assert _sample_value(
        families,
        "idq_exporter_collection_errors",
        "idq_exporter_collection_errors_total",
        section="pipelines",
    ) == 1.0
    assert _sample_value(
        families,
        "idq_exporter_collection_errors",
        "idq_exporter_collection_errors_total",
        section="datasets",
    ) == 0.0


def test_prometheus_statsd_and_compose_monitoring_configs_valid() -> None:
    root = Path(__file__).resolve().parents[2]
    yaml = YAML(typ="safe")

    prom_cfg = yaml.load((root / "monitoring" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
    assert prom_cfg["global"]["scrape_interval"]
    jobs = {job["job_name"]: job for job in prom_cfg["scrape_configs"]}
    assert set(jobs.keys()) >= {"prometheus", "metrics-exporter", "statsd-exporter", "postgres-exporter", "alertmanager"}
    assert jobs["metrics-exporter"]["static_configs"][0]["targets"] == ["metrics-exporter:9108"]
    assert jobs["statsd-exporter"]["static_configs"][0]["targets"] == ["statsd-exporter:9102"]
    assert jobs["postgres-exporter"]["static_configs"][0]["targets"] == ["postgres-exporter:9187"]
    assert jobs["alertmanager"]["static_configs"][0]["targets"] == ["alertmanager:9093"]
    assert "/etc/prometheus/alerts.yml" in prom_cfg["rule_files"]

    alerts_cfg = yaml.load((root / "monitoring" / "prometheus" / "alerts.yml").read_text(encoding="utf-8"))
    alert_names = {rule["alert"] for grp in alerts_cfg["groups"] for rule in grp["rules"]}
    assert alert_names == {
        "IdqPostgresDown",
        "IdqAirflowDown",
        "IdqAirflowSchedulerUnhealthy",
        "IdqMetricsExporterDown",
        "IdqPipelineRunFailed",
        "IdqPipelineTaskRetrying",
        "IdqCriticalQualityFailure",
        "IdqHighSeverityAnomaliesSpike",
        "IdqAuthFailureSpike",
        "IdqLowStorageSpace",
    }

    am_cfg = yaml.load((root / "monitoring" / "alertmanager" / "alertmanager.yml").read_text(encoding="utf-8"))
    assert am_cfg["route"]["receiver"]
    assert any(r["name"] == am_cfg["route"]["receiver"] for r in am_cfg["receivers"])

    ds_cfg = yaml.load(
        (root / "monitoring" / "grafana" / "provisioning" / "datasources" / "prometheus.yml").read_text(encoding="utf-8")
    )
    assert ds_cfg["datasources"][0]["uid"] == "prometheus"
    assert ds_cfg["datasources"][0]["url"] == "http://prometheus:9090"

    dash_prov = yaml.load(
        (root / "monitoring" / "grafana" / "provisioning" / "dashboards" / "dashboards.yml").read_text(encoding="utf-8")
    )
    assert dash_prov["providers"][0]["options"]["path"] == "/etc/grafana/provisioning/dashboards"

    dashboard = json.loads(
        (root / "monitoring" / "grafana" / "provisioning" / "dashboards" / "idq_platform_overview.json").read_text(
            encoding="utf-8"
        )
    )
    assert dashboard["uid"] == "idq-platform-overview"
    panel_titles = {p["title"] for p in dashboard["panels"]}
    assert {
        "PostgreSQL Availability",
        "Airflow Availability",
        "Airflow Scheduler Health",
        "Exporter Health",
        "Storage Free Capacity (%)",
        "Configured Pipelines by State",
        "Pipeline Run Outcomes",
        "Average Quality Score",
        "Critical Quality Failures",
        "Anomalies by Severity",
        "Anomalies by Detection Method",
        "PostgreSQL Active Connections",
        "PostgreSQL Database Size",
        "Airflow Scheduler & Executor Metrics",
    }.issubset(panel_titles)

    statsd_cfg = yaml.load((root / "monitoring" / "statsd" / "statsd_mapping.yml").read_text(encoding="utf-8"))
    mappings = statsd_cfg["mappings"]
    assert len(mappings) >= 8
    matches = {entry["match"] for entry in mappings}
    assert "airflow.scheduler_heartbeat" in matches
    assert "airflow.ti.finish.*.*.*" in matches

    compose_cfg = yaml.load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose_cfg["services"]
    for svc in ("metrics-exporter", "statsd-exporter", "postgres-exporter", "prometheus", "alertmanager", "grafana"):
        assert svc in services
        assert "healthcheck" in services[svc]
    assert services["airflow-webserver"]["environment"]["AIRFLOW__METRICS__STATSD_ON"] == "true"
    assert services["airflow-webserver"]["environment"]["AIRFLOW__METRICS__STATSD_HOST"] == "statsd-exporter"
    assert services["grafana"]["environment"]["GF_SECURITY_ADMIN_PASSWORD"] == "${GRAFANA_ADMIN_PASSWORD}"
    assert {"prometheus_data", "alertmanager_data", "grafana_data"}.issubset(set(compose_cfg["volumes"]))

