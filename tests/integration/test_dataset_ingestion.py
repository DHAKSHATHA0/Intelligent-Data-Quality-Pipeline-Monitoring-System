"""Integration tests for dataset ingestion, persistence, duplicate filenames, and RBAC."""

from __future__ import annotations

import uuid
from io import BytesIO

import openpyxl
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import (
    AccessPermission,
    Dataset,
    DatasetColumn,
    DatasetFormat,
    DatasetStatus,
    DatasetVersion,
    StorageBackend,
    UserRole,
    VersionKind,
)
from backend.ingestion.storage import LocalDatasetStorage
from backend.services.auth_service import create_user, set_user_active
from backend.services.dataset_service import (
    download_dataset_bytes,
    get_dataset,
    grant_dataset_access,
    list_dataset_access,
    list_datasets,
    preview_dataset,
    revoke_dataset_access,
    upload_dataset,
)
from backend.services.errors import IngestionError, PermissionDenied


def _make_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Cover"
    ws1.append(["note"])
    ws1.append(["ignore"])
    ws2 = wb.create_sheet("Orders")
    ws2.append(["order_id", "amount", "paid"])
    ws2.append([101, 49.95, True])
    ws2.append([102, 120.00, False])
    ws2.append([103, 15.50, True])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_upload_csv_xlsx_json_preserves_files_and_handles_duplicates(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="ingestor@example.com",
        username="ingestor",
        full_name="Ingestor User",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)

    csv_v1 = b"id,region,amount\n1,North,10.5\n2,South,20.0\n"
    csv_v2 = b"id,region,amount\n1,East,99.0\n2,West,55.5\n3,North,12.0\n"

    ds1 = upload_dataset(
        db,
        owner,
        filename=r"C:\uploads\sales.csv",
        data=csv_v1,
        dataset_name="Q1 Sales",
        content_type="text/csv",
        storage=storage,
    )
    ds2 = upload_dataset(
        db,
        owner,
        filename="sales.csv",
        data=csv_v2,
        dataset_name="Q2 Sales",
        content_type="text/csv",
        storage=storage,
    )

    assert ds1.id != ds2.id
    assert ds1.storage_key != ds2.storage_key
    assert ds1.original_filename == "sales.csv"
    assert ds1.storage_backend == StorageBackend.LOCAL
    assert ds1.status == DatasetStatus.UPLOADED
    assert ds1.row_count == 2
    assert ds1.column_count == 3
    assert ds2.row_count == 3
    assert storage.get_bytes(ds1.storage_key) == csv_v1
    assert storage.get_bytes(ds2.storage_key) == csv_v2

    xlsx_bytes = _make_xlsx_bytes()
    ds_xlsx = upload_dataset(
        db,
        owner,
        filename="orders.xlsx",
        data=xlsx_bytes,
        sheet_name="Orders",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        storage=storage,
    )
    assert ds_xlsx.file_format == DatasetFormat.XLSX
    assert ds_xlsx.row_count == 3
    assert ds_xlsx.column_count == 3

    json_bytes = b'[{"sku": "A1", "qty": 4}, {"sku": "B2", "qty": 7}]'
    ds_json = upload_dataset(
        db,
        owner,
        filename="inventory.json",
        data=json_bytes,
        content_type="application/json",
        storage=storage,
    )
    assert ds_json.file_format == DatasetFormat.JSON
    assert ds_json.row_count == 2

    # Verify DB persistence of version + columns
    version = db.scalar(select(DatasetVersion).where(DatasetVersion.dataset_id == ds_xlsx.id))
    assert version is not None
    assert version.version_number == 1
    assert version.kind == VersionKind.ORIGINAL
    assert version.config_json["selected_sheet"] == "Orders"
    cols = db.scalars(
        select(DatasetColumn).where(DatasetColumn.version_id == version.id).order_by(DatasetColumn.position)
    ).all()
    assert [(c.name, c.inferred_type) for c in cols] == [
        ("order_id", "integer"),
        ("amount", "float"),
        ("paid", "boolean"),
    ]

    # Preview pagination and download
    page1 = preview_dataset(db, owner, ds_xlsx.id, limit=2, offset=0, storage=storage)
    page2 = preview_dataset(db, owner, ds_xlsx.id, limit=2, offset=2, storage=storage)
    assert page1.total_rows == 3
    assert len(page1.rows) == 2
    assert len(page2.rows) == 1
    assert page2.rows[0]["order_id"] == 103

    dl_name, dl_bytes = download_dataset_bytes(db, owner, ds_xlsx.id, storage=storage)
    assert dl_name == "orders.xlsx"
    assert dl_bytes == xlsx_bytes

    # Search, filter, and pagination in list_datasets
    filtered, total_sales = list_datasets(db, owner, search="Sales", file_format=DatasetFormat.CSV, limit=1, offset=0)
    assert total_sales == 2
    assert len(filtered) == 1


def test_upload_rollback_cleans_up_storage_if_db_fails(db: Session, tmp_path, monkeypatch) -> None:
    owner = create_user(
        db,
        email="rollback@example.com",
        username="rollback",
        full_name="Rollback User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    storage = LocalDatasetStorage(tmp_path)

    def _boom():
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(db, "commit", _boom)
    with pytest.raises(RuntimeError, match="simulated db failure"):
        upload_dataset(db, owner, filename="fail.csv", data=b"a,b\n1,2\n", storage=storage)

    assert list(tmp_path.rglob("*")) == [tmp_path / "raw"] or not any(p.is_file() for p in tmp_path.rglob("*"))


def test_dataset_ownership_and_sharing_permissions_enforced_in_services(db: Session, tmp_path) -> None:
    admin = create_user(
        db,
        email="admin@example.com",
        username="adminuser",
        full_name="Admin User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,  # First user becomes ADMIN
    )
    owner = create_user(
        db,
        email="owner@example.com",
        username="owner",
        full_name="Owner Analyst",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    peer = create_user(
        db,
        email="peer@example.com",
        username="peer",
        full_name="Peer Engineer",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)
    ds = upload_dataset(db, owner, filename="private.csv", data=b"k,v\nx,1\n", storage=storage)

    # Peer cannot list, inspect, preview, download, or share owner's dataset
    peer_items, peer_total = list_datasets(db, peer)
    assert peer_total == 0 and peer_items == []
    with pytest.raises(PermissionDenied):
        get_dataset(db, peer, ds.id)
    with pytest.raises(PermissionDenied):
        preview_dataset(db, peer, ds.id, storage=storage)
    with pytest.raises(PermissionDenied):
        download_dataset_bytes(db, peer, ds.id, storage=storage)
    with pytest.raises(PermissionDenied):
        grant_dataset_access(db, peer, ds.id, target_user_id=peer.id, permission=AccessPermission.READ)

    # Admin can see and inspect all datasets
    admin_items, admin_total = list_datasets(db, admin)
    assert admin_total == 1 and admin_items[0].id == ds.id
    assert get_dataset(db, admin, ds.id).can_manage_access

    # Owner grants READ access to peer
    grant_dataset_access(db, owner, ds.id, target_user_id=peer.id, permission=AccessPermission.READ)
    assert len(list_dataset_access(db, owner, ds.id)) == 1
    assert list_datasets(db, peer)[1] == 1
    peer_detail = get_dataset(db, peer, ds.id)
    assert not peer_detail.can_write
    assert not peer_detail.can_manage_access
    assert preview_dataset(db, peer, ds.id, storage=storage).total_rows == 1

    # Owner upgrades grant to WRITE, then revokes it
    grant_dataset_access(db, owner, ds.id, target_user_id=peer.id, permission=AccessPermission.WRITE)
    assert get_dataset(db, peer, ds.id).can_write
    revoke_dataset_access(db, owner, ds.id, target_user_id=peer.id)
    with pytest.raises(PermissionDenied):
        get_dataset(db, peer, ds.id)

    # Disabled user cannot upload or read
    disabled_peer = set_user_active(db, admin, peer.id, active=False)
    with pytest.raises(PermissionDenied):
        upload_dataset(db, disabled_peer, filename="x.csv", data=b"a\n1\n", storage=storage)

    # Invalid missing dataset returns same PermissionDenied
    with pytest.raises(PermissionDenied):
        get_dataset(db, owner, uuid.uuid4())
    with pytest.raises(IngestionError):
        grant_dataset_access(db, owner, ds.id, target_user_id=owner.id, permission=AccessPermission.WRITE)
