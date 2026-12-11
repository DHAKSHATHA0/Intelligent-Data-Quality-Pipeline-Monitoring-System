"""Integration tests for Phase 11 reporting service, DB persistence, RBAC, and cleanup."""

from __future__ import annotations

import csv
import hashlib
import io
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.analytics.kpi import ColumnMapping
from backend.cleaning.operations import OperationSpec
from backend.core.config import get_settings
from backend.database.models import (
    LogLevel,
    Pipeline,
    PipelineBusinessStatus,
    PipelineLog,
    PipelineRun,
    PipelineTaskRun,
    Report,
    ReportFormat,
    ReportType,
    RuleSeverity,
    TaskStatus,
    UserRole,
)
from backend.ingestion.storage import LocalDatasetStorage
from backend.ml.anomaly_detector import AnomalyDetectionConfig
from backend.reporting import exporters as rep_exporters
from backend.reporting.report_service import (
    delete_report,
    download_report,
    export_report,
    generate_report,
    get_report,
    list_reports,
)
from backend.services.analytics_service import run_analytics
from backend.services.anomaly_service import run_anomaly_detection
from backend.services.auth_service import AuthenticatedUser, create_user
from backend.services.cleaning_service import apply_cleaning
from backend.services.dataset_service import grant_dataset_access, revoke_dataset_access, upload_dataset
from backend.services.errors import PermissionDenied, QualityError
from backend.services.profiling_service import run_profiling
from backend.services.quality_service import create_validation_rule, generate_starter_rules, run_validation
from backend.database.models import AccessPermission, QualityDimension


def _make_user(db: Session, role: UserRole, prefix: str) -> AuthenticatedUser:
    uid = uuid.uuid4().hex[:8]
    return create_user(
        db,
        email=f"{prefix}-{uid}@example.com",
        username=f"{prefix}{uid}",
        full_name=f"{prefix.title()} User",
        password="forest-path-19",
        role=role,
        allow_admin=(role == UserRole.ADMIN),
    )


def test_generate_all_seven_report_categories_and_exports(db: Session, tmp_path) -> None:
    storage = LocalDatasetStorage(tmp_path)
    owner = _make_user(db, UserRole.DATA_ENGINEER, "repeng")

    csv_payload = (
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
        owner,
        filename="orders_report.csv",
        data=csv_payload,
        dataset_name="Orders Report Dataset",
        storage=storage,
    )
    orig_hash = hashlib.sha256(csv_payload).hexdigest()

    # 1. Profiling
    snap = run_profiling(db, owner, ds.id, storage=storage)
    prof_rep = generate_report(
        db,
        owner,
        report_type=ReportType.DATASET_PROFILING,
        dataset_id=ds.id,
        export_format=ReportFormat.PDF,
        snapshot_id=snap.summary.id,
        storage=storage,
    )
    assert prof_rep.summary.report_type == ReportType.DATASET_PROFILING
    assert prof_rep.summary.source_refs["profiling_snapshot_id"] == str(snap.summary.id)
    assert any(sec.key == "profiling" and sec.available for sec in prof_rep.sections)

    # 2. Data Quality
    generate_starter_rules(db, owner, ds.id)
    create_validation_rule(
        db,
        owner,
        ds.id,
        name="Price below 5000",
        dimension=QualityDimension.VALIDITY,
        rule_type="numeric_range",
        column_name="price",
        config={"min_value": 1, "max_value": 5000},
        severity=RuleSeverity.CRITICAL,
        weight=20.0,
    )
    val_run = run_validation(db, owner, ds.id, storage=storage)
    qual_rep = generate_report(
        db,
        owner,
        report_type=ReportType.DATA_QUALITY,
        dataset_id=ds.id,
        export_format=ReportFormat.CSV,
        validation_run_id=val_run.summary.id,
        storage=storage,
    )
    assert qual_rep.summary.source_refs["validation_run_id"] == str(val_run.summary.id)
    qual_csv = download_report(db, owner, qual_rep.summary.id, storage=storage)
    assert qual_csv.export_format == ReportFormat.CSV
    assert b"Price below 5000" in qual_csv.data

    # 3. Data Cleaning
    clean_run = apply_cleaning(
        db,
        owner,
        ds.id,
        [
            OperationSpec("remove_duplicates", {"keep": "first"}),
            OperationSpec("handle_missing", {"strategy": "median", "columns": ["price"]}),
        ],
        approved=True,
        storage=storage,
    )
    clean_rep = generate_report(
        db,
        owner,
        report_type=ReportType.DATA_CLEANING,
        dataset_id=ds.id,
        export_format=ReportFormat.PDF,
        cleaning_run_id=clean_run.summary.id,
        storage=storage,
    )
    assert clean_rep.summary.source_refs["cleaning_run_id"] == str(clean_run.summary.id)
    clean_sec = next(s for s in clean_rep.sections if s.key == "data_cleaning")
    assert clean_sec.available is True
    assert any(k == "Rows Removed" or k == "Rows Modified / Removed" for k, _ in clean_sec.metrics)

    # 4. Business Analytics
    ana_run = run_analytics(
        db,
        owner,
        ds.id,
        mapping=ColumnMapping(
            unit_price_col="price",
            quantity_col="quantity",
            order_id_col="order_id",
            category_col="category",
            date_col="order_date",
        ),
        storage=storage,
    )
    ana_rep = generate_report(
        db,
        owner,
        report_type=ReportType.BUSINESS_ANALYTICS,
        dataset_id=ds.id,
        export_format=ReportFormat.CSV,
        analytics_run_id=ana_run.summary.id,
        storage=storage,
    )
    ana_csv = download_report(db, owner, ana_rep.summary.id, storage=storage)
    ana_rows = list(csv.DictReader(io.StringIO(ana_csv.data.decode("utf-8"))))
    assert any("total_revenue" in str(r.values()) for r in ana_rows)

    # 5. Anomaly Detection
    anom_run = run_anomaly_detection(
        db,
        owner,
        ds.id,
        config=AnomalyDetectionConfig(enable_iqr=True, enable_zscore=True),
        storage=storage,
    )
    anom_rep = generate_report(
        db,
        owner,
        report_type=ReportType.ANOMALY_DETECTION,
        dataset_id=ds.id,
        export_format=ReportFormat.PDF,
        anomaly_run_id=anom_run.summary.id,
        storage=storage,
    )
    assert anom_rep.summary.source_refs["anomaly_run_id"] == str(anom_run.summary.id)
    anom_sec = next(s for s in anom_rep.sections if s.key == "anomaly_detection")
    assert anom_sec.available is True

    # 6. Pipeline Execution (with retry and failure + secret redaction check)
    pipe = Pipeline(
        name=f"pipe-{uuid.uuid4().hex[:6]}",
        description="Test pipeline",
        dataset_id=ds.id,
        owner_id=owner.id,
        is_active=True,
    )
    db.add(pipe)
    db.flush()
    t_start = datetime.now(timezone.utc) - timedelta(seconds=35)
    t_end = datetime.now(timezone.utc)
    prun = PipelineRun(
        pipeline_id=pipe.id,
        dataset_id=ds.id,
        airflow_dag_id="data_quality_pipeline",
        airflow_dag_run_id=f"dag_{uuid.uuid4().hex[:10]}",
        business_status=PipelineBusinessStatus.FAILED,
        triggered_by=owner.id,
        started_at=t_start,
        finished_at=t_end,
        error_message="Task anomaly_step failed after API sk-secret9876543210abcdef leak check",
    )
    db.add(prun)
    db.flush()
    db.add_all(
        [
            PipelineTaskRun(
                pipeline_run_id=prun.id,
                task_id="profile_task",
                status=TaskStatus.SUCCESS,
                try_number=1,
                started_at=t_start,
                finished_at=t_start + timedelta(seconds=10),
            ),
            PipelineTaskRun(
                pipeline_run_id=prun.id,
                task_id="anomaly_task",
                status=TaskStatus.FAILED,
                try_number=2,
                started_at=t_start + timedelta(seconds=12),
                finished_at=t_end,
                error_message="Timeout connecting with key sk-secret9876543210abcdef",
            ),
            PipelineLog(
                pipeline_run_id=prun.id,
                level=LogLevel.ERROR,
                message="Pipeline failed during retry #2",
            ),
        ]
    )
    db.commit()

    pipe_rep = generate_report(
        db,
        owner,
        report_type=ReportType.PIPELINE_EXECUTION,
        pipeline_run_id=prun.id,
        export_format=ReportFormat.PDF,
        storage=storage,
    )
    assert pipe_rep.summary.dataset_id == ds.id
    assert pipe_rep.summary.source_refs["pipeline_run_id"] == str(prun.id)
    pipe_pdf = download_report(db, owner, pipe_rep.summary.id, storage=storage)
    assert pipe_pdf.data.startswith(b"%PDF-")
    assert b"sk-secret9876543210abcdef" not in pipe_pdf.data

    # 7. Comprehensive Dataset Report (complete + cross-format export)
    comp_rep = generate_report(
        db,
        owner,
        report_type=ReportType.COMPREHENSIVE_DATASET,
        dataset_id=ds.id,
        export_format=ReportFormat.PDF,
        storage=storage,
    )
    assert len(comp_rep.sections) == 7
    assert all(sec.available for sec in comp_rep.sections)

    comp_pdf = export_report(db, owner, comp_rep.summary.id, export_format=ReportFormat.PDF, storage=storage)
    comp_csv = export_report(db, owner, comp_rep.summary.id, export_format=ReportFormat.CSV, storage=storage)
    assert comp_pdf.data.startswith(b"%PDF-")
    assert len(comp_csv.data.decode("utf-8").splitlines()) > 5

    # Verify original dataset payload remains completely unmodified
    assert storage.get_bytes(ds.storage_key) == csv_payload
    assert hashlib.sha256(storage.get_bytes(ds.storage_key)).hexdigest() == orig_hash


def test_comprehensive_report_missing_sections_persistence_rbac_and_cleanup(db: Session, tmp_path, monkeypatch) -> None:
    storage = LocalDatasetStorage(tmp_path)
    owner = _make_user(db, UserRole.DATA_ANALYST, "repowner")
    colleague = _make_user(db, UserRole.DATA_ANALYST, "reppeer")
    admin = _make_user(db, UserRole.ADMIN, "repadmin")

    ds = upload_dataset(
        db,
        owner,
        filename="partial.csv",
        data=b"id,val\n1,10\n2,20\n",
        dataset_name="Partial Dataset",
        storage=storage,
    )
    # Only profiling exists — validation, cleaning, analytics, anomaly, pipeline are missing
    run_profiling(db, owner, ds.id, storage=storage)

    comp = generate_report(
        db,
        owner,
        report_type=ReportType.COMPREHENSIVE_DATASET,
        dataset_id=ds.id,
        export_format=ReportFormat.PDF,
        storage=storage,
    )
    available_map = {sec.key: sec.available for sec in comp.sections}
    assert available_map["dataset_overview"] is True
    assert available_map["profiling"] is True
    assert available_map["data_quality"] is False
    assert available_map["data_cleaning"] is False
    assert available_map["business_analytics"] is False
    assert available_map["anomaly_detection"] is False
    assert available_map["pipeline_execution"] is False
    assert len(comp.limitations) >= 5

    # Report ownership isolation: even Admin cannot read/download/delete Owner's private report
    assert list_reports(db, admin) == []
    assert list_reports(db, colleague) == []
    for intruder in (colleague, admin):
        with pytest.raises(PermissionDenied):
            get_report(db, intruder, comp.summary.id)
        with pytest.raises(PermissionDenied):
            download_report(db, intruder, comp.summary.id, storage=storage)
        with pytest.raises(PermissionDenied):
            export_report(db, intruder, comp.summary.id, export_format=ReportFormat.CSV, storage=storage)
        with pytest.raises(PermissionDenied):
            delete_report(db, intruder, comp.summary.id, storage=storage)

    # Unauthorized user cannot generate report on private dataset
    with pytest.raises(PermissionDenied):
        generate_report(
            db,
            colleague,
            report_type=ReportType.DATASET_PROFILING,
            dataset_id=ds.id,
            storage=storage,
        )

    # Grant READ access -> colleague generates own report -> revoke READ -> colleague blocked on download/export
    grant_dataset_access(db, owner, ds.id, target_user_id=colleague.id, permission=AccessPermission.READ)
    col_rep = generate_report(
        db,
        colleague,
        report_type=ReportType.DATASET_PROFILING,
        dataset_id=ds.id,
        export_format=ReportFormat.PDF,
        storage=storage,
    )
    assert len(list_reports(db, colleague)) == 1
    revoke_dataset_access(db, owner, ds.id, target_user_id=colleague.id)
    assert list_reports(db, colleague) == []
    with pytest.raises(PermissionDenied):
        get_report(db, colleague, col_rep.summary.id)
    with pytest.raises(PermissionDenied):
        download_report(db, colleague, col_rep.summary.id, storage=storage)
    with pytest.raises(PermissionDenied):
        export_report(db, colleague, col_rep.summary.id, export_format=ReportFormat.CSV, storage=storage)

    # Delete owner's report removes both DB row and stored artifact file
    artifact_key = comp.summary.storage_key
    assert storage.exists(artifact_key)
    delete_report(db, owner, comp.summary.id, storage=storage)
    assert not storage.exists(artifact_key)
    assert db.get(Report, comp.summary.id) is None

    # Failed export cleanup: simulate commit error -> no DB record and no stray report artifact left
    before_reports = len(db.scalars(select(Report)).all())
    def boom_commit() -> None:
        raise RuntimeError("Simulated DB commit failure")

    monkeypatch.setattr(db, "commit", boom_commit)
    with pytest.raises(RuntimeError, match="Simulated DB commit failure"):
        generate_report(
            db,
            owner,
            report_type=ReportType.DATASET_PROFILING,
            dataset_id=ds.id,
            export_format=ReportFormat.PDF,
            storage=storage,
        )
    monkeypatch.undo()
    after_reports = len(db.scalars(select(Report)).all())
    assert after_reports == before_reports
    reports_dir = tmp_path / "reports" / str(owner.id)
    remaining_files = list(reports_dir.glob("*")) if reports_dir.exists() else []
    assert remaining_files == []
