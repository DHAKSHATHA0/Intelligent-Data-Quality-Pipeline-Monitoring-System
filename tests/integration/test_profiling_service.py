"""Integration tests for profiling persistence, snapshot comparison, and authorization."""

from __future__ import annotations

from io import BytesIO

import openpyxl
import pytest
from sqlalchemy.orm import Session

from backend.database.models import (
    AccessPermission,
    DatasetVersion,
    UserRole,
    VersionKind,
)
from backend.ingestion.storage import LocalDatasetStorage, generate_storage_key
from backend.services.auth_service import create_user
from backend.services.dataset_service import grant_dataset_access, upload_dataset
from backend.services.errors import PermissionDenied
from backend.services.profiling_service import (
    compare_profiling_snapshots,
    get_profiling_snapshot,
    list_profiling_snapshots,
    run_profiling,
)


def _xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Metrics"
    ws.append(["region", "revenue"])
    ws.append(["North", 100])
    ws.append(["South", 200])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_profiling_persists_snapshots_for_csv_xlsx_json_without_modifying_files(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="prof-owner@example.com",
        username="profowner",
        full_name="Profiler Owner",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    storage = LocalDatasetStorage(tmp_path)

    csv_raw = b"id,score,group\n1,10,A\n2,20,B\n2,20,B\n"
    ds_csv = upload_dataset(db, owner, filename="scores.csv", data=csv_raw, storage=storage)
    snap_csv = run_profiling(db, owner, ds_csv.id, storage=storage)

    assert snap_csv.summary.row_count == 3
    assert snap_csv.summary.column_count == 3
    assert snap_csv.summary.duplicate_row_count == 1
    assert storage.get_bytes(ds_csv.storage_key) == csv_raw

    xlsx_raw = _xlsx_bytes()
    ds_xlsx = upload_dataset(db, owner, filename="metrics.xlsx", data=xlsx_raw, storage=storage)
    snap_xlsx = run_profiling(db, owner, ds_xlsx.id, storage=storage)
    assert snap_xlsx.summary.row_count == 2
    assert storage.get_bytes(ds_xlsx.storage_key) == xlsx_raw

    json_raw = b'[{"sku": "A", "qty": 5}, {"sku": "B", "qty": null}]'
    ds_json = upload_dataset(db, owner, filename="stock.json", data=json_raw, storage=storage)
    snap_json = run_profiling(db, owner, ds_json.id, storage=storage)
    assert snap_json.summary.row_count == 2
    assert snap_json.summary.total_missing_pct == 25.0
    assert storage.get_bytes(ds_json.storage_key) == json_raw

    listed = list_profiling_snapshots(db, owner, ds_csv.id)
    assert len(listed) == 1
    fetched = get_profiling_snapshot(db, owner, ds_csv.id, snap_csv.summary.id)
    assert fetched.summary.id == snap_csv.summary.id


def test_historical_snapshot_comparison_and_authorization(db: Session, tmp_path) -> None:
    admin = create_user(
        db,
        email="prof-admin@example.com",
        username="profadmin",
        full_name="Prof Admin",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    owner = create_user(
        db,
        email="prof-user@example.com",
        username="profuser",
        full_name="Prof User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    reader = create_user(
        db,
        email="prof-reader@example.com",
        username="profreader",
        full_name="Prof Reader",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    stranger = create_user(
        db,
        email="prof-stranger@example.com",
        username="profstranger",
        full_name="Prof Stranger",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)

    ds = upload_dataset(
        db,
        owner,
        filename="orders.csv",
        data=b"id,amount,region\n1,10,North\n2,20,South\n",
        storage=storage,
    )
    snap_v1 = run_profiling(db, owner, ds.id, storage=storage)

    # Register a v2 version with an extra row, a missing value, and a new category
    v2_key = generate_storage_key(ds.id, 2, "orders.csv", prefix="processed")
    storage.put_bytes(v2_key, b"id,amount,region\n1,10,North\n2,,East\n3,60,East\n")
    v2 = DatasetVersion(
        dataset_id=ds.id,
        version_number=2,
        kind=VersionKind.CLEANED,
        storage_key=v2_key,
        row_count=3,
        column_count=3,
        created_by=owner.id,
    )
    db.add(v2)
    db.commit()
    snap_v2 = run_profiling(db, owner, ds.id, version_id=v2.id, storage=storage)

    # Authorization checks
    with pytest.raises(PermissionDenied):
        run_profiling(db, stranger, ds.id, storage=storage)
    with pytest.raises(PermissionDenied):
        list_profiling_snapshots(db, stranger, ds.id)

    grant_dataset_access(db, owner, ds.id, target_user_id=reader.id, permission=AccessPermission.READ)
    assert len(list_profiling_snapshots(db, reader, ds.id)) == 2
    with pytest.raises(PermissionDenied):
        run_profiling(db, reader, ds.id, storage=storage)

    cmp_result = compare_profiling_snapshots(db, reader, ds.id, snap_v1.summary.id, snap_v2.summary.id)
    assert cmp_result.comparison["summary"]["row_count_delta"] == 1
    dist_map = {item["column"]: item for item in cmp_result.comparison["distribution_changes"]}
    assert "East" in dist_map["region"]["new_categories"]

    # Admin can profile any dataset
    admin_snap = run_profiling(db, admin, ds.id, storage=storage)
    assert admin_snap.summary.version_number == 2
