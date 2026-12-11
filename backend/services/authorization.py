"""Dataset authorization. Missing datasets and forbidden datasets both return false."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models import AccessPermission, Dataset, DatasetAccess, UserRole
from backend.services.auth_service import AuthenticatedUser


def user_can_manage_pipelines(actor: AuthenticatedUser) -> bool:
    return actor.is_active and actor.role in {UserRole.ADMIN, UserRole.DATA_ENGINEER}


def user_can_read_dataset(session: Session, actor: AuthenticatedUser, dataset_id: uuid.UUID) -> bool:
    dataset = _dataset(session, dataset_id)
    if dataset is None or not actor.is_active:
        return False
    if actor.role == UserRole.ADMIN or dataset.owner_id == actor.id:
        return True
    return _grant(session, dataset_id, actor.id, {AccessPermission.READ, AccessPermission.WRITE})


def user_can_write_dataset(session: Session, actor: AuthenticatedUser, dataset_id: uuid.UUID) -> bool:
    dataset = _dataset(session, dataset_id)
    if dataset is None or not actor.is_active:
        return False
    if actor.role == UserRole.ADMIN or dataset.owner_id == actor.id:
        return True
    return _grant(session, dataset_id, actor.id, {AccessPermission.WRITE})


def _dataset(session: Session, dataset_id: uuid.UUID) -> Dataset | None:
    return session.get(Dataset, dataset_id)


def _grant(
    session: Session,
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
    permissions: set[AccessPermission],
) -> bool:
    grant = session.scalar(
        select(DatasetAccess.id).where(
            DatasetAccess.dataset_id == dataset_id,
            DatasetAccess.user_id == user_id,
            DatasetAccess.permission.in_(tuple(permissions)),
        )
    )
    return grant is not None
