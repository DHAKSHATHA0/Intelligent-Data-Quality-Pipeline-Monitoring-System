"""Dataset ingestion, metadata registration, retrieval, preview, and access grants."""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

import pandas as pd
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend.core.config import get_settings
from backend.database.models import (
    AccessPermission,
    Dataset,
    DatasetAccess,
    DatasetColumn,
    DatasetFormat,
    DatasetStatus,
    DatasetVersion,
    StorageBackend,
    User,
    UserRole,
    VersionKind,
)
from backend.ingestion.readers import read_tabular_bytes
from backend.ingestion.sources import UploadedFileSource
from backend.ingestion.storage import (
    DatasetStorage,
    generate_storage_key,
    get_storage,
    resolve_storage_backend,
)
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset, user_can_write_dataset
from backend.services.errors import IngestionError, PermissionDenied, StorageError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DatasetSummary:
    id: uuid.UUID
    name: str
    original_filename: str
    file_format: DatasetFormat
    file_size_bytes: int
    content_hash: str | None
    owner_id: uuid.UUID
    owner_username: str
    storage_backend: StorageBackend
    storage_key: str
    status: DatasetStatus
    schema_fingerprint: str | None
    row_count: int | None
    column_count: int | None
    created_at: datetime


@dataclass(frozen=True)
class DatasetColumnInfo:
    position: int
    name: str
    inferred_type: str


@dataclass(frozen=True)
class DatasetVersionInfo:
    id: uuid.UUID
    version_number: int
    kind: VersionKind
    storage_key: str
    row_count: int | None
    column_count: int | None
    config_json: dict[str, Any] | None
    created_at: datetime


@dataclass(frozen=True)
class DatasetDetail:
    summary: DatasetSummary
    versions: tuple[DatasetVersionInfo, ...]
    columns: tuple[DatasetColumnInfo, ...]
    can_write: bool
    can_manage_access: bool


@dataclass(frozen=True)
class DatasetPreview:
    columns: tuple[str, ...]
    rows: list[dict[str, Any]]
    total_rows: int
    offset: int
    limit: int


@dataclass(frozen=True)
class DatasetAccessGrant:
    user_id: uuid.UUID
    username: str
    email: str
    full_name: str
    permission: AccessPermission
    created_at: datetime


@dataclass(frozen=True)
class ShareableUser:
    id: uuid.UUID
    username: str
    email: str
    full_name: str
    role: UserRole


def upload_dataset(
    session: Session,
    actor: AuthenticatedUser,
    *,
    filename: str,
    data: bytes,
    dataset_name: str | None = None,
    content_type: str | None = None,
    sheet_name: str | None = None,
    storage: DatasetStorage | None = None,
) -> DatasetSummary:
    """Validate, persist raw file outside PostgreSQL, and register dataset metadata."""
    if not actor.is_active:
        raise PermissionDenied("Your account is disabled.")

    settings = get_settings()
    source = UploadedFileSource(
        raw_filename=filename,
        data=data,
        max_bytes=settings.max_upload_bytes,
        content_type=content_type,
        sheet_name=sheet_name,
    )
    parsed = source.load()

    resolved_name = _resolve_dataset_name(dataset_name, source.display_filename)
    dataset_id = uuid.uuid4()
    active_storage = storage or get_storage(settings)
    storage_key = generate_storage_key(dataset_id, 1, source.safe_filename, prefix="raw")
    content_hash = hashlib.sha256(data).hexdigest()

    active_storage.put_bytes(storage_key, data)
    try:
        dataset = Dataset(
            id=dataset_id,
            name=resolved_name,
            original_filename=source.display_filename,
            file_format=source.file_format,
            file_size_bytes=source.file_size_bytes,
            content_hash=content_hash,
            owner_id=actor.id,
            storage_backend=active_storage.backend_type,
            storage_key=storage_key,
            status=DatasetStatus.UPLOADED,
            schema_fingerprint=parsed.schema_fingerprint,
        )
        session.add(dataset)
        session.flush()

        version = DatasetVersion(
            dataset_id=dataset.id,
            version_number=1,
            kind=VersionKind.ORIGINAL,
            storage_key=storage_key,
            row_count=parsed.row_count,
            column_count=parsed.column_count,
            config_json=parsed.read_config or None,
            created_by=actor.id,
        )
        session.add(version)
        session.flush()

        for position, col_name, inferred_type in parsed.columns:
            session.add(
                DatasetColumn(
                    version_id=version.id,
                    position=position,
                    name=col_name,
                    inferred_type=inferred_type,
                )
            )

        session.commit()
        session.refresh(dataset)
    except Exception:
        session.rollback()
        try:
            active_storage.delete(storage_key)
        except StorageError:
            logger.warning("Failed to clean up storage key %s after DB error.", storage_key)
        raise

    logger.info(
        "dataset_uploaded dataset_id=%s owner_id=%s format=%s rows=%s cols=%s",
        dataset.id,
        actor.id,
        dataset.file_format.value,
        parsed.row_count,
        parsed.column_count,
    )
    return DatasetSummary(
        id=dataset.id,
        name=dataset.name,
        original_filename=dataset.original_filename,
        file_format=dataset.file_format,
        file_size_bytes=dataset.file_size_bytes,
        content_hash=dataset.content_hash,
        owner_id=dataset.owner_id,
        owner_username=actor.username,
        storage_backend=dataset.storage_backend,
        storage_key=dataset.storage_key,
        status=dataset.status,
        schema_fingerprint=dataset.schema_fingerprint,
        row_count=parsed.row_count,
        column_count=parsed.column_count,
        created_at=dataset.created_at,
    )


def list_datasets(
    session: Session,
    actor: AuthenticatedUser,
    *,
    search: str | None = None,
    file_format: DatasetFormat | None = None,
    limit: int = 25,
    offset: int = 0,
) -> tuple[list[DatasetSummary], int]:
    """List datasets the active user is authorized to read, with search and pagination."""
    if not actor.is_active:
        return [], 0

    clamped_limit = max(1, min(limit, 200))
    clamped_offset = max(0, offset)

    filters = []
    if actor.role != UserRole.ADMIN:
        granted_ids = select(DatasetAccess.dataset_id).where(DatasetAccess.user_id == actor.id)
        filters.append(or_(Dataset.owner_id == actor.id, Dataset.id.in_(granted_ids)))

    if search and search.strip():
        escaped = _escape_like(search.strip())
        pattern = f"%{escaped}%"
        filters.append(
            or_(
                Dataset.name.ilike(pattern, escape="\\"),
                Dataset.original_filename.ilike(pattern, escape="\\"),
            )
        )

    if file_format is not None:
        filters.append(Dataset.file_format == file_format)

    total = session.scalar(select(func.count()).select_from(Dataset).where(*filters)) or 0

    latest_version_subq = (
        select(
            DatasetVersion.dataset_id,
            func.max(DatasetVersion.version_number).label("max_version"),
        )
        .group_by(DatasetVersion.dataset_id)
        .subquery()
    )

    stmt = (
        select(
            Dataset,
            User.username,
            DatasetVersion.row_count,
            DatasetVersion.column_count,
        )
        .join(User, User.id == Dataset.owner_id)
        .outerjoin(latest_version_subq, latest_version_subq.c.dataset_id == Dataset.id)
        .outerjoin(
            DatasetVersion,
            (DatasetVersion.dataset_id == Dataset.id)
            & (DatasetVersion.version_number == latest_version_subq.c.max_version),
        )
        .where(*filters)
        .order_by(Dataset.created_at.desc(), Dataset.id.desc())
        .limit(clamped_limit)
        .offset(clamped_offset)
    )
    rows = session.execute(stmt).all()
    items = [
        DatasetSummary(
            id=ds.id,
            name=ds.name,
            original_filename=ds.original_filename,
            file_format=ds.file_format,
            file_size_bytes=ds.file_size_bytes,
            content_hash=ds.content_hash,
            owner_id=ds.owner_id,
            owner_username=owner_username,
            storage_backend=ds.storage_backend,
            storage_key=ds.storage_key,
            status=ds.status,
            schema_fingerprint=ds.schema_fingerprint,
            row_count=row_count,
            column_count=column_count,
            created_at=ds.created_at,
        )
        for ds, owner_username, row_count, column_count in rows
    ]
    return items, int(total)


def count_accessible_datasets(session: Session, actor: AuthenticatedUser) -> int:
    """Count datasets visible to `actor`."""
    _items, total = list_datasets(session, actor, limit=1, offset=0)
    return total


def get_dataset(session: Session, actor: AuthenticatedUser, dataset_id: uuid.UUID) -> DatasetDetail:
    """Retrieve dataset metadata, versions, and column definitions after read authorization."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    row = session.execute(
        select(Dataset, User.username)
        .join(User, User.id == Dataset.owner_id)
        .where(Dataset.id == dataset_id)
    ).one_or_none()
    if row is None:
        raise PermissionDenied("Dataset not found or you do not have access to it.")
    dataset, owner_username = row

    version_rows = session.scalars(
        select(DatasetVersion)
        .where(DatasetVersion.dataset_id == dataset.id)
        .order_by(DatasetVersion.version_number.asc())
    ).all()
    versions = tuple(
        DatasetVersionInfo(
            id=v.id,
            version_number=v.version_number,
            kind=v.kind,
            storage_key=v.storage_key,
            row_count=v.row_count,
            column_count=v.column_count,
            config_json=v.config_json,
            created_at=v.created_at,
        )
        for v in version_rows
    )

    columns: tuple[DatasetColumnInfo, ...] = ()
    latest_version = version_rows[-1] if version_rows else None
    if latest_version is not None:
        col_rows = session.scalars(
            select(DatasetColumn)
            .where(DatasetColumn.version_id == latest_version.id)
            .order_by(DatasetColumn.position.asc())
        ).all()
        columns = tuple(
            DatasetColumnInfo(position=c.position, name=c.name, inferred_type=c.inferred_type)
            for c in col_rows
        )

    summary = DatasetSummary(
        id=dataset.id,
        name=dataset.name,
        original_filename=dataset.original_filename,
        file_format=dataset.file_format,
        file_size_bytes=dataset.file_size_bytes,
        content_hash=dataset.content_hash,
        owner_id=dataset.owner_id,
        owner_username=owner_username,
        storage_backend=dataset.storage_backend,
        storage_key=dataset.storage_key,
        status=dataset.status,
        schema_fingerprint=dataset.schema_fingerprint,
        row_count=latest_version.row_count if latest_version else None,
        column_count=latest_version.column_count if latest_version else None,
        created_at=dataset.created_at,
    )
    can_write = user_can_write_dataset(session, actor, dataset.id)
    can_manage = actor.is_active and (actor.role == UserRole.ADMIN or dataset.owner_id == actor.id)
    return DatasetDetail(
        summary=summary,
        versions=versions,
        columns=columns,
        can_write=can_write,
        can_manage_access=can_manage,
    )


def preview_dataset(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None = None,
    limit: int = 50,
    offset: int = 0,
    storage: DatasetStorage | None = None,
) -> DatasetPreview:
    """Return a paginated slice of rows from stored dataset bytes."""
    dataset, version = _authorized_dataset_and_version(session, actor, dataset_id, version_id=version_id)
    active_storage = _resolve_storage_for_dataset(dataset, storage)
    raw_bytes = active_storage.get_bytes(version.storage_key)

    config = version.config_json or {}
    parsed = read_tabular_bytes(
        dataset.file_format,
        raw_bytes,
        sheet_name=config.get("selected_sheet"),
        encoding=config.get("encoding"),
    )

    clamped_limit = max(1, min(limit, 500))
    clamped_offset = max(0, offset)
    page_df = parsed.dataframe.iloc[clamped_offset : clamped_offset + clamped_limit]
    records = _dataframe_to_preview_rows(page_df)
    return DatasetPreview(
        columns=tuple(str(c) for c in page_df.columns),
        rows=records,
        total_rows=parsed.row_count,
        offset=clamped_offset,
        limit=clamped_limit,
    )


def download_dataset_bytes(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None = None,
    storage: DatasetStorage | None = None,
) -> tuple[str, bytes]:
    """Retrieve preserved raw bytes for download after read authorization."""
    dataset, version = _authorized_dataset_and_version(session, actor, dataset_id, version_id=version_id)
    active_storage = _resolve_storage_for_dataset(dataset, storage)
    return dataset.original_filename, active_storage.get_bytes(version.storage_key)


def list_dataset_access(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
) -> list[DatasetAccessGrant]:
    """List explicit read/write grants for a dataset (owner or admin only)."""
    _require_access_manager(session, actor, dataset_id)
    rows = session.execute(
        select(DatasetAccess, User)
        .join(User, User.id == DatasetAccess.user_id)
        .where(DatasetAccess.dataset_id == dataset_id)
        .order_by(User.username.asc())
    ).all()
    return [
        DatasetAccessGrant(
            user_id=user.id,
            username=user.username,
            email=user.email,
            full_name=user.full_name,
            permission=grant.permission,
            created_at=grant.created_at,
        )
        for grant, user in rows
    ]


def list_shareable_users(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
) -> list[ShareableUser]:
    """Return active users eligible to receive a dataset access grant."""
    dataset = _require_access_manager(session, actor, dataset_id)
    rows = session.scalars(
        select(User)
        .where(User.is_active.is_(True), User.id != dataset.owner_id)
        .order_by(User.username.asc())
    ).all()
    return [
        ShareableUser(
            id=u.id,
            username=u.username,
            email=u.email,
            full_name=u.full_name,
            role=u.role,
        )
        for u in rows
    ]


def grant_dataset_access(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    target_user_id: uuid.UUID,
    permission: AccessPermission,
) -> DatasetAccessGrant:
    """Grant or update `read` / `write` access on a dataset for an active user."""
    dataset = _require_access_manager(session, actor, dataset_id)
    if target_user_id == dataset.owner_id:
        raise IngestionError("The dataset owner already has full access.", "invalid_access_target")

    target = session.get(User, target_user_id)
    if target is None or not target.is_active:
        raise IngestionError("Target user was not found or is disabled.", "invalid_access_target")

    existing = session.scalar(
        select(DatasetAccess).where(
            DatasetAccess.dataset_id == dataset_id,
            DatasetAccess.user_id == target_user_id,
        )
    )
    if existing is None:
        existing = DatasetAccess(
            dataset_id=dataset_id,
            user_id=target_user_id,
            permission=permission,
        )
        session.add(existing)
    else:
        existing.permission = permission
    session.commit()
    session.refresh(existing)
    return DatasetAccessGrant(
        user_id=target.id,
        username=target.username,
        email=target.email,
        full_name=target.full_name,
        permission=existing.permission,
        created_at=existing.created_at,
    )


def revoke_dataset_access(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    target_user_id: uuid.UUID,
) -> None:
    """Remove an explicit access grant for `target_user_id`."""
    _require_access_manager(session, actor, dataset_id)
    existing = session.scalar(
        select(DatasetAccess).where(
            DatasetAccess.dataset_id == dataset_id,
            DatasetAccess.user_id == target_user_id,
        )
    )
    if existing is not None:
        session.delete(existing)
        session.commit()


def _authorized_dataset_and_version(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None,
) -> tuple[Dataset, DatasetVersion]:
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    if version_id is not None:
        version = session.scalar(
            select(DatasetVersion).where(
                DatasetVersion.id == version_id,
                DatasetVersion.dataset_id == dataset.id,
            )
        )
    else:
        version = session.scalar(
            select(DatasetVersion)
            .where(DatasetVersion.dataset_id == dataset.id)
            .order_by(DatasetVersion.version_number.asc())
        )
    if version is None:
        raise StorageError("Dataset version record was not found.", "version_not_found")
    return dataset, version


def _require_access_manager(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
) -> Dataset:
    dataset = session.get(Dataset, dataset_id)
    if dataset is None or not actor.is_active:
        raise PermissionDenied("Dataset not found or you do not have permission to manage its access.")
    if actor.role != UserRole.ADMIN and dataset.owner_id != actor.id:
        raise PermissionDenied("Only the dataset owner or an administrator can manage dataset access.")
    return dataset


def _resolve_storage_for_dataset(dataset: Dataset, override: DatasetStorage | None) -> DatasetStorage:
    return resolve_storage_backend(dataset.storage_backend, override=override)


def _resolve_dataset_name(raw_name: str | None, display_filename: str) -> str:
    if raw_name is not None:
        cleaned = " ".join(raw_name.split())
        if cleaned:
            return cleaned[:200]
    stem = PurePosixPath(display_filename).stem.strip()
    return (stem or "Untitled dataset")[:200]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _dataframe_to_preview_rows(df: pd.DataFrame) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in df.to_dict(orient="records"):
        clean_record: dict[str, Any] = {}
        for key, value in record.items():
            if pd.isna(value):
                clean_record[str(key)] = None
            elif hasattr(value, "item"):
                clean_record[str(key)] = value.item()
            else:
                clean_record[str(key)] = value
        rows.append(clean_record)
    return rows
