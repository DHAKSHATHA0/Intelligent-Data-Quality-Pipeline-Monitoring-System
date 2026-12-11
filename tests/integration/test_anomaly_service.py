"""Integration tests for anomaly persistence, human classification, drift, and RBAC."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import (
    AccessPermission,
    Anomaly,
    AnomalyMethod,
    AnomalyRun,
    DatasetVersion,
    RunStatus,
    UserRole,
    VersionKind,
)
from backend.ingestion.storage import LocalDatasetStorage, generate_storage_key
from backend.ml.anomaly_detector import AnomalyDetectionConfig
from backend.services.anomaly_service import (
    classify_anomaly,
    compare_anomaly_runs,
    get_anomaly_run,
    list_anomaly_runs,
    run_anomaly_detection,
)
from backend.services.auth_service import create_user
from backend.services.dataset_service import grant_dataset_access, upload_dataset
from backend.services.errors import PermissionDenied, StorageError
from backend.services.profiling_service import run_profiling


def test_anomaly_persistence_drift_classification_and_history(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="ml-owner@example.com",
        username="mlowner",
        full_name="ML Owner",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)

    # Baseline clean v1 dataset
    v1_lines = ["id,amount,region"] + [f"{i},{10.0 + (i % 3)},North" for i in range(1, 25)]
    v1_bytes = "\n".join(v1_lines).encode("utf-8")
    ds = upload_dataset(db, owner, filename="txns.csv", data=v1_bytes, storage=storage)
    snap1 = run_profiling(db, owner, ds.id, storage=storage)

    run1 = run_anomaly_detection(db, owner, ds.id, storage=storage)
    assert storage.get_bytes(ds.storage_key) == v1_bytes

    # v2 introduces an extreme outlier, new category, and shifted mean
    v2_lines = ["id,amount,region"] + [f"{i},{100.0 + (i % 3)},NewRegion" for i in range(1, 24)] + ["24,50000.0,NewRegion"]
    v2_key = generate_storage_key(ds.id, 2, "txns.csv", prefix="processed")
    storage.put_bytes(v2_key, "\n".join(v2_lines).encode("utf-8"))
    v2 = DatasetVersion(
        dataset_id=ds.id,
        version_number=2,
        kind=VersionKind.CLEANED,
        storage_key=v2_key,
        row_count=24,
        column_count=3,
        created_by=owner.id,
    )
    db.add(v2)
    db.commit()

    run2 = run_anomaly_detection(
        db,
        owner,
        ds.id,
        version_id=v2.id,
        baseline_snapshot_id=snap1.summary.id,
        config=AnomalyDetectionConfig(iforest_contamination=0.05),
        storage=storage,
    )
    assert run2.summary.anomaly_count >= 2
    assert db.scalar(select(AnomalyRun).where(AnomalyRun.id == run2.summary.id)) is not None
    persisted = db.scalars(select(Anomaly).where(Anomaly.anomaly_run_id == run2.summary.id)).all()
    assert len(persisted) == run2.summary.anomaly_count
    assert all(a.is_data_error is None for a in persisted)
    assert any(a.method in {AnomalyMethod.DISTRIBUTION_SHIFT, AnomalyMethod.NEW_CATEGORY} for a in persisted)

    # Human review classification persists
    reviewed = classify_anomaly(db, owner, ds.id, persisted[0].id, is_data_error=False)
    assert reviewed.is_data_error is False

    runs = list_anomaly_runs(db, owner, ds.id)
    assert len(runs) == 2
    assert get_anomaly_run(db, owner, ds.id, run2.summary.id).summary.id == run2.summary.id

    cmp_data = compare_anomaly_runs(db, owner, ds.id, run1.summary.id, run2.summary.id)
    assert cmp_data["count_after"] == run2.summary.anomaly_count


def test_anomaly_authorization_enforced(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="anom-owner@example.com",
        username="anomowner",
        full_name="Anom Owner",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    reader = create_user(
        db,
        email="anom-reader@example.com",
        username="anomreader",
        full_name="Anom Reader",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    stranger = create_user(
        db,
        email="anom-stranger@example.com",
        username="anomstranger",
        full_name="Anom Stranger",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)

    lines = ["id,val"] + [f"{i},{10 if i < 15 else 9999}" for i in range(1, 16)]
    ds = upload_dataset(db, owner, filename="vals.csv", data="\n".join(lines).encode("utf-8"), storage=storage)
    run = run_anomaly_detection(db, owner, ds.id, storage=storage)

    with pytest.raises(PermissionDenied):
        run_anomaly_detection(db, stranger, ds.id, storage=storage)
    with pytest.raises(PermissionDenied):
        list_anomaly_runs(db, stranger, ds.id)
    with pytest.raises(PermissionDenied):
        get_anomaly_run(db, stranger, ds.id, run.summary.id)

    grant_dataset_access(db, owner, ds.id, target_user_id=reader.id, permission=AccessPermission.READ)
    assert len(list_anomaly_runs(db, reader, ds.id)) == 1
    assert get_anomaly_run(db, reader, ds.id, run.summary.id).summary.id == run.summary.id
    with pytest.raises(PermissionDenied):
        run_anomaly_detection(db, reader, ds.id, storage=storage)
    with pytest.raises(PermissionDenied):
        classify_anomaly(db, reader, ds.id, run.anomalies[0].id, is_data_error=True)


def test_failed_anomaly_run_is_persisted_in_history(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="anom-fail@example.com",
        username="anomfail",
        full_name="Anom Failure",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    storage = LocalDatasetStorage(tmp_path)
    ds = upload_dataset(
        db,
        owner,
        filename="fail.csv",
        data=b"id,val\n1,10\n2,20\n",
        storage=storage,
    )
    # Remove stored object so execution fails during load without corrupting dataset metadata
    (tmp_path / ds.storage_key).unlink()

    cfg = AnomalyDetectionConfig(enable_zscore=True, enable_iqr=False, enable_isolation_forest=False)
    with pytest.raises(StorageError):
        run_anomaly_detection(db, owner, ds.id, config=cfg, storage=storage)

    runs = list_anomaly_runs(db, owner, ds.id)
    assert len(runs) == 1
    failed_run = runs[0]
    assert failed_run.status == RunStatus.FAILED
    assert failed_run.anomaly_count == 0
    assert failed_run.finished_at is not None
    assert "error_message" in failed_run.summary_json
    assert failed_run.summary_json["selected_methods"] == [
        "Z-score",
        "Modified Z-score (MAD)",
        "Volume & schema drift",
        "Time-series anomalies",
    ]
