"""Ownership and explicit grants. Administrators can read every dataset."""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from backend.database.models import (
    AccessPermission,
    Dataset,
    DatasetAccess,
    DatasetFormat,
    DatasetStatus,
    StorageBackend,
    UserRole,
)
from backend.services.auth_service import create_user
from backend.services.authorization import user_can_read_dataset, user_can_write_dataset


def test_dataset_access_follows_ownership_and_grants(db: Session) -> None:
    admin = create_user(
        db,
        email="admin@example.com",
        username="adminuser",
        full_name="Admin User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    owner = create_user(
        db,
        email="owner@example.com",
        username="owner",
        full_name="Owner User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    stranger = create_user(
        db,
        email="stranger@example.com",
        username="stranger",
        full_name="Stranger User",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    dataset = Dataset(
        name="Orders",
        original_filename="orders.csv",
        file_format=DatasetFormat.CSV,
        file_size_bytes=128,
        owner_id=owner.id,
        storage_backend=StorageBackend.LOCAL,
        storage_key=f"raw/{uuid.uuid4()}/orders.csv",
        status=DatasetStatus.UPLOADED,
    )
    db.add(dataset)
    db.commit()

    missing = uuid.uuid4()
    assert user_can_read_dataset(db, owner, dataset.id)
    assert user_can_write_dataset(db, owner, dataset.id)
    assert user_can_read_dataset(db, admin, dataset.id)
    assert not user_can_read_dataset(db, stranger, dataset.id)
    assert not user_can_read_dataset(db, stranger, missing)
    assert not user_can_write_dataset(db, owner, missing)

    db.add(DatasetAccess(dataset_id=dataset.id, user_id=stranger.id, permission=AccessPermission.READ))
    db.commit()
    assert user_can_read_dataset(db, stranger, dataset.id)
    assert not user_can_write_dataset(db, stranger, dataset.id)

    grant = db.query(DatasetAccess).one()
    grant.permission = AccessPermission.WRITE
    db.commit()
    assert user_can_write_dataset(db, stranger, dataset.id)
