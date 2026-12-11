"""Integration tests for versioned data cleaning, rollback, downloads, and RBAC."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.cleaning.operations import OperationSpec
from backend.database.models import (
    AccessPermission,
    CleaningOperation,
    CleaningRun,
    DatasetStatus,
    DatasetVersion,
    RunStatus,
    UserRole,
    VersionKind,
)
from backend.ingestion.storage import LocalDatasetStorage
from backend.services.auth_service import create_user
from backend.services.cleaning_service import (
    apply_cleaning,
    download_dataset_version,
    get_cleaning_run,
    list_cleaning_runs,
    preview_cleaning,
)
from backend.services.dataset_service import get_dataset, grant_dataset_access, upload_dataset
from backend.services.errors import CleaningError, PermissionDenied


def test_cleaning_creates_new_versions_preserves_original_and_supports_downloads(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="clean-owner@example.com",
        username="cleanowner",
        full_name="Clean Owner",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)

    raw_bytes = b"id,name,price\n1,  alice  ,10.5\n1,  alice  ,10.5\n2,bob,\n"
    ds = upload_dataset(db, owner, filename="sales.csv", data=raw_bytes, storage=storage)

    ops = [
        OperationSpec("clean_strings", {"columns": ["name"], "strip_whitespace": True, "case_mode": "title"}),
        OperationSpec("remove_duplicates", {"keep": "first"}),
        OperationSpec("handle_missing", {"strategy": "median", "columns": ["price"]}),
    ]

    # Preview does not create version or modify original
    preview = preview_cleaning(db, owner, ds.id, ops, storage=storage)
    assert preview.rows_in == 3
    assert preview.rows_out == 2
    assert preview.rows_removed == 1
    assert preview.missing_cells_before == 1
    assert preview.missing_cells_after == 0
    assert len(get_dataset(db, owner, ds.id).versions) == 1

    # Unapproved execution is blocked
    with pytest.raises(CleaningError) as unapproved:
        apply_cleaning(db, owner, ds.id, ops, approved=False, storage=storage)
    assert unapproved.value.code == "approval_required"

    # Approved execution creates v2 cleaned version
    run_detail = apply_cleaning(db, owner, ds.id, ops, approved=True, storage=storage)
    assert run_detail.summary.status == RunStatus.SUCCEEDED
    assert run_detail.summary.source_version_number == 1
    assert run_detail.summary.output_version_number == 2
    assert run_detail.summary.rows_in == 3
    assert run_detail.summary.rows_out == 2
    assert len(run_detail.operations) == 3

    detail = get_dataset(db, owner, ds.id)
    assert detail.summary.status == DatasetStatus.CLEANED
    assert len(detail.versions) == 2
    v1, v2 = detail.versions
    assert v1.kind == VersionKind.ORIGINAL
    assert v2.kind == VersionKind.CLEANED
    assert v2.storage_key.startswith(f"processed/{ds.id}/v2_")

    # Original uploaded file bytes are completely preserved
    orig_name, orig_dl = download_dataset_version(db, owner, ds.id, v1.id, storage=storage)
    assert orig_name == "sales.csv"
    assert orig_dl == raw_bytes

    clean_name, clean_dl = download_dataset_version(db, owner, ds.id, v2.id, storage=storage)
    assert clean_name == "sales_v2_cleaned.csv"
    assert b"Alice" in clean_dl
    assert clean_dl != raw_bytes

    # Chaining a second cleaning run from v2 creates v3 without overwriting v2
    run2 = apply_cleaning(
        db,
        owner,
        ds.id,
        [OperationSpec("clean_strings", {"columns": ["name"], "case_mode": "upper"})],
        approved=True,
        source_version_id=v2.id,
        storage=storage,
    )
    assert run2.summary.source_version_number == 2
    assert run2.summary.output_version_number == 3
    assert len(list_cleaning_runs(db, owner, ds.id)) == 2


def test_failed_cleaning_records_audit_without_creating_incomplete_version(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="clean-fail@example.com",
        username="cleanfail",
        full_name="Clean Fail",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    storage = LocalDatasetStorage(tmp_path)
    ds = upload_dataset(db, owner, filename="bad.csv", data=b"id,val\n1,abc\n", storage=storage)

    ops = [
        OperationSpec("clean_strings", {"columns": ["val"], "strip_whitespace": True}),
        OperationSpec("convert_types", {"columns": ["val"], "target_type": "integer", "on_error": "fail"}),
    ]
    with pytest.raises(CleaningError):
        apply_cleaning(db, owner, ds.id, ops, approved=True, storage=storage)

    versions = db.scalars(select(DatasetVersion).where(DatasetVersion.dataset_id == ds.id)).all()
    assert len(versions) == 1  # No v2 created
    runs = list_cleaning_runs(db, owner, ds.id)
    assert len(runs) == 1
    assert runs[0].status == RunStatus.FAILED
    assert runs[0].output_version_id is None
    detail = get_cleaning_run(db, owner, ds.id, runs[0].id)
    assert [op.status for op in detail.operations] == [RunStatus.SUCCEEDED, RunStatus.FAILED]


def test_cleaning_authorization_enforced(db: Session, tmp_path) -> None:
    owner = create_user(
        db,
        email="c-owner@example.com",
        username="cowner",
        full_name="C Owner",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    reader = create_user(
        db,
        email="c-reader@example.com",
        username="creader",
        full_name="C Reader",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    stranger = create_user(
        db,
        email="c-stranger@example.com",
        username="cstranger",
        full_name="C Stranger",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    storage = LocalDatasetStorage(tmp_path)
    ds = upload_dataset(db, owner, filename="data.csv", data=b"a\n 1 \n", storage=storage)
    ops = [OperationSpec("clean_strings", {"columns": ["a"], "strip_whitespace": True})]
    run = apply_cleaning(db, owner, ds.id, ops, approved=True, storage=storage)

    with pytest.raises(PermissionDenied):
        preview_cleaning(db, stranger, ds.id, ops, storage=storage)
    with pytest.raises(PermissionDenied):
        apply_cleaning(db, stranger, ds.id, ops, approved=True, storage=storage)
    with pytest.raises(PermissionDenied):
        list_cleaning_runs(db, stranger, ds.id)

    grant_dataset_access(db, owner, ds.id, target_user_id=reader.id, permission=AccessPermission.READ)
    assert len(list_cleaning_runs(db, reader, ds.id)) == 1
    assert download_dataset_version(db, reader, ds.id, run.summary.output_version_id, storage=storage)[0] == "data_v2_cleaned.csv"
    with pytest.raises(PermissionDenied):
        apply_cleaning(db, reader, ds.id, ops, approved=True, storage=storage)
