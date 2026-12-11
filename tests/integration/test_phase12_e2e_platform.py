"""Full end-to-end Phase 12 integration test across all 12 platform subsystems with S3 storage."""

from __future__ import annotations

import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy.orm import Session

from backend.ai.embeddings import REQUIRED_EMBEDDING_DIMENSIONS
from backend.analytics.kpi import ColumnMapping
from backend.cleaning.operations import OperationSpec
from backend.core.config import Settings
from backend.database.models import (
    AccessPermission,
    Pipeline,
    PipelineRun,
    QualityDimension,
    ReportFormat,
    ReportType,
    RuleSeverity,
    StorageBackend,
    UserRole,
)
from backend.database.models import PipelineBusinessStatus
from backend.ingestion.storage import S3DatasetStorage
from backend.ml.anomaly_detector import AnomalyDetectionConfig
from backend.monitoring.collector import IdqMetricsCollector, build_metrics_registry
from backend.pipelines.airflow_client import AirflowClient, AirflowHealth
from backend.pipelines.task_runner import PIPELINE_TASK_ORDER, run_pipeline_stage
from backend.reporting.report_service import download_report, export_report, generate_report, get_report
from backend.services.ai_service import ask_assistant, get_conversation, ingest_document
from backend.services.analytics_service import run_analytics
from backend.services.anomaly_service import run_anomaly_detection
from backend.services.auth_service import create_user, login as auth_login, user_from_token
from backend.services.cleaning_service import apply_cleaning, download_dataset_version
from backend.services.dataset_service import (
    download_dataset_bytes,
    get_dataset,
    grant_dataset_access,
    revoke_dataset_access,
    upload_dataset,
)
from backend.services.errors import PermissionDenied
from backend.services.profiling_service import run_profiling
from backend.services.quality_service import create_validation_rule, generate_starter_rules, run_validation
from backend.database.models import DocumentSource
from tests.unit.test_s3_storage_and_security import FakeS3Client


def test_complete_end_to_end_workflow_with_s3_rbac_monitoring_ai_and_reporting(db: Session) -> None:
    fake_s3_client = FakeS3Client()
    s3_storage = S3DatasetStorage(
        bucket_name="idq-integration-test-bucket",
        region="us-east-1",
        dataset_prefix="datasets",
        report_prefix="reports",
        client=fake_s3_client,
    )

    # 1. Authentication & RBAC users
    eng_email = f"p12-eng-{uuid.uuid4().hex[:8]}@example.com"
    eng = create_user(
        db,
        email=eng_email,
        username=f"p12eng{uuid.uuid4().hex[:5]}",
        full_name="Phase12 Engineer",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    peer = create_user(
        db,
        email=f"p12-peer-{uuid.uuid4().hex[:8]}@example.com",
        username=f"p12peer{uuid.uuid4().hex[:5]}",
        full_name="Phase12 Peer",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    _logged_user, token = auth_login(db, eng_email, "forest-path-19")
    assert user_from_token(db, token) is not None

    # 2. Dataset ingestion directly into S3 storage backend
    raw_csv = (
        b"order_id,category,price,quantity,order_date\n"
        b"1,Tech,100.0,2,2026-01-10\n"
        b"2,Office,50.0,1,2026-02-15\n"
        b"3,Tech,200.0,3,2026-03-01\n"
        b"3,Tech,200.0,3,2026-03-01\n"
        b"4,Office,,2,2026-03-10\n"
        b"5,Tech,9999.0,1,2026-03-12\n"
    )
    ds = upload_dataset(
        db,
        eng,
        filename="e2e_s3.csv",
        data=raw_csv,
        dataset_name="Phase12 S3 Sales",
        storage=s3_storage,
    )
    assert ds.storage_backend == StorageBackend.S3
    assert s3_storage.exists(ds.storage_key)

    # 3. Profiling from S3
    snap = run_profiling(db, eng, ds.id, storage=s3_storage)
    assert snap.summary.row_count == 6

    # 4. Data Quality validation from S3
    generate_starter_rules(db, eng, ds.id)
    create_validation_rule(
        db,
        eng,
        ds.id,
        name="Max price 5000",
        dimension=QualityDimension.VALIDITY,
        rule_type="numeric_range",
        column_name="price",
        config={"min_value": 1, "max_value": 5000},
        severity=RuleSeverity.CRITICAL,
        weight=25.0,
    )
    val = run_validation(db, eng, ds.id, storage=s3_storage)
    assert val.summary.has_critical_failure is True

    # 5. Cleaning creates v2 artifact in S3 while preserving v1 raw bytes
    cleaned = apply_cleaning(
        db,
        eng,
        ds.id,
        [
            OperationSpec("remove_duplicates", {"keep": "first"}),
            OperationSpec("handle_missing", {"strategy": "median", "columns": ["price"]}),
        ],
        approved=True,
        storage=s3_storage,
    )
    assert cleaned.summary.output_version_id is not None
    assert s3_storage.get_bytes(ds.storage_key) == raw_csv
    _fname, cleaned_bytes = download_dataset_version(
        db, eng, ds.id, cleaned.summary.output_version_id, storage=s3_storage
    )
    assert b"order_id,category,price" in cleaned_bytes

    # 6. Analytics & 7. Anomaly Detection reading from S3
    ana = run_analytics(
        db,
        eng,
        ds.id,
        version_id=cleaned.summary.output_version_id,
        mapping=ColumnMapping(unit_price_col="price", quantity_col="quantity", order_id_col="order_id"),
        storage=s3_storage,
    )
    assert "total_revenue" in ana.metrics["kpis"]["kpis"]

    anom = run_anomaly_detection(
        db,
        eng,
        ds.id,
        version_id=cleaned.summary.output_version_id,
        config=AnomalyDetectionConfig(enable_iqr=True, enable_zscore=True),
        storage=s3_storage,
    )
    assert anom.summary.anomaly_count >= 1

    # 8. Airflow orchestration stage runner over S3
    pipe = Pipeline(
        name=f"p12-pipe-{uuid.uuid4().hex[:6]}",
        description="Phase 12 S3 orchestration",
        dataset_id=ds.id,
        owner_id=eng.id,
        is_active=True,
    )
    db.add(pipe)
    db.flush()
    prun = PipelineRun(
        pipeline_id=pipe.id,
        dataset_id=ds.id,
        version_id=cleaned.summary.output_version_id,
        airflow_dag_id="data_quality_pipeline",
        airflow_dag_run_id=f"p12_{uuid.uuid4().hex[:10]}",
        business_status=PipelineBusinessStatus.QUEUED,
        triggered_by=eng.id,
        config_json={"enabled_stages": ["profiling", "quality", "analytics", "anomaly"]},
        summary_json={"active_version_id": str(cleaned.summary.output_version_id)},
    )
    db.add(prun)
    db.commit()
    for task_id in PIPELINE_TASK_ORDER:
        stage_out = run_pipeline_stage(db, pipeline_run_id=prun.id, task_id=task_id, storage=s3_storage)
        assert stage_out["pipeline_run_id"] == str(prun.id)

    # 9. Monitoring collector reads live DB + recognizes storage_backend='s3' safely
    @contextmanager
    def _reuse_session():
        yield db

    class _FakeAirflow(AirflowClient):
        def health(self) -> AirflowHealth:
            return AirflowHealth(available=True, scheduler_status="healthy", metadatabase_status="healthy", message="ok")

    s3_settings = Settings(
        app_env="development",
        storage_backend="s3",
        s3_bucket_name="idq-integration-test-bucket",
        aws_region="us-east-1",
    )
    collector = IdqMetricsCollector(
        session_factory=_reuse_session,
        airflow_client_factory=_FakeAirflow,
        settings_provider=lambda: s3_settings,
    )
    registry = build_metrics_registry(collector=collector, include_runtime_collectors=False)
    samples = {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for mf in registry.collect()
        for s in mf.samples
    }
    assert samples[("idq_storage_backend_info", (("backend", "s3"),))] == 1.0
    assert samples[("idq_datasets_total", (("file_format", "csv"), ("status", "cleaned")))] == 1.0
    assert samples[("idq_exporter_collection_errors_total", (("section", "storage"),))] == 0.0

    # 10. AI Evidence & Offline RAG Assistant over S3 dataset results
    doc = ingest_document(
        db,
        eng,
        title="S3 Dataset Dictionary",
        source_type=DocumentSource.DATA_DICTIONARY,
        body="Price column records transaction unit amounts in USD.",
        dataset_id=ds.id,
    )
    assert doc.summary.chunk_count >= 1
    assert REQUIRED_EMBEDDING_DIMENSIONS == 1536
    ask = ask_assistant(
        db,
        eng,
        question="What is the latest validation quality status and anomaly summary for Phase12 S3 Sales?",
        dataset_id=ds.id,
    )
    assert ask.response.degraded_mode is True
    assert "Phase12 S3 Sales" in ask.assistant_message.content

    # 11. Reporting & PDF/CSV export stored directly in S3
    report = generate_report(
        db,
        eng,
        report_type=ReportType.COMPREHENSIVE_DATASET,
        dataset_id=ds.id,
        export_format=ReportFormat.PDF,
        storage=s3_storage,
    )
    assert report.summary.storage_backend == StorageBackend.S3
    assert s3_storage.exists(report.summary.storage_key)
    assert all(sec.available for sec in report.sections)

    pdf_dl = download_report(db, eng, report.summary.id, storage=s3_storage)
    assert pdf_dl.data.startswith(b"%PDF-")
    csv_exp = export_report(db, eng, report.summary.id, export_format=ReportFormat.CSV, storage=s3_storage)
    assert b"Max price 5000" in csv_exp.data

    # 12. Cross-user RBAC & S3 download revocation enforcement
    with pytest.raises(PermissionDenied):
        get_dataset(db, peer, ds.id)
    with pytest.raises(PermissionDenied):
        download_dataset_bytes(db, peer, ds.id, storage=s3_storage)
    with pytest.raises(PermissionDenied):
        get_report(db, peer, report.summary.id)
    with pytest.raises(PermissionDenied):
        download_report(db, peer, report.summary.id, storage=s3_storage)

    grant_dataset_access(db, eng, ds.id, target_user_id=peer.id, permission=AccessPermission.READ)
    _fn, dl_bytes = download_dataset_bytes(db, peer, ds.id, storage=s3_storage)
    assert dl_bytes == raw_csv
    # Private report remains isolated from peer even when dataset is shared!
    with pytest.raises(PermissionDenied):
        download_report(db, peer, report.summary.id, storage=s3_storage)
    # Peer generates own report, then access revoked -> blocked from S3 download
    peer_rep = generate_report(
        db,
        peer,
        report_type=ReportType.DATASET_PROFILING,
        dataset_id=ds.id,
        export_format=ReportFormat.PDF,
        storage=s3_storage,
    )
    revoke_dataset_access(db, eng, ds.id, target_user_id=peer.id)
    with pytest.raises(PermissionDenied):
        download_dataset_bytes(db, peer, ds.id, storage=s3_storage)
    with pytest.raises(PermissionDenied):
        download_report(db, peer, peer_rep.summary.id, storage=s3_storage)
    with pytest.raises(PermissionDenied):
        get_conversation(db, peer, ask.conversation.id)
