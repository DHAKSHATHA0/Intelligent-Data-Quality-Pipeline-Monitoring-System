"""Storage abstraction for dataset and report payloads outside PostgreSQL (Local & AWS S3)."""

from __future__ import annotations

import logging
import re
import uuid
from abc import ABC, abstractmethod
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import BotoCoreError, ClientError

from backend.core.config import Settings, get_settings
from backend.database.models import StorageBackend
from backend.services.errors import StorageError

logger = logging.getLogger(__name__)
_VALID_PREFIX_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def validate_storage_key(key: str) -> PurePosixPath:
    """Validate and normalize a relative POSIX storage key, rejecting traversal."""
    if not key or "\x00" in key or "\\" in key:
        raise StorageError("Invalid storage key.", "invalid_storage_key")
    if key.startswith("/") or (len(key) >= 2 and key[1] == ":"):
        raise StorageError("Storage keys must be relative.", "invalid_storage_key")
    if any(ord(ch) < 32 for ch in key):
        raise StorageError("Storage key contains unsupported control characters.", "invalid_storage_key")

    parts = key.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise StorageError("Storage key contains an unsafe path segment.", "invalid_storage_key")

    return PurePosixPath(*parts)


def normalize_s3_prefix(prefix: str, *, default: str = "") -> str:
    """Validate and normalize an optional S3 prefix without leading/trailing slashes."""
    clean = (prefix or "").strip().strip("/")
    if not clean:
        return default
    if "\\" in clean or "\x00" in clean or ".." in clean.split("/") or not _VALID_PREFIX_RE.fullmatch(clean):
        raise StorageError("Invalid S3 prefix configuration.", "invalid_storage_config")
    return clean


def generate_storage_key(
    dataset_id: uuid.UUID,
    version_number: int,
    safe_filename: str,
    *,
    prefix: str = "raw",
) -> str:
    """Generate a unique, non-colliding relative key for an uploaded or derived file."""
    clean_prefix = prefix.strip("/")
    if clean_prefix not in {"raw", "processed"}:
        raise StorageError("Unsupported storage prefix.", "invalid_storage_key")
    unique_tag = uuid.uuid4().hex[:12]
    key = f"{clean_prefix}/{dataset_id}/v{version_number}_{unique_tag}_{safe_filename}"
    validate_storage_key(key)
    return key


class DatasetStorage(ABC):
    """Backend-agnostic object storage contract for dataset and report payloads."""

    backend_type: StorageBackend

    @abstractmethod
    def put_bytes(self, key: str, data: bytes) -> str:
        """Persist raw bytes at `key` without overwriting existing files."""

    @abstractmethod
    def get_bytes(self, key: str) -> bytes:
        """Read the full payload stored at `key`."""

    @abstractmethod
    def open_read(self, key: str) -> BinaryIO:
        """Open a binary stream for reading the payload stored at `key`."""

    @abstractmethod
    def exists(self, key: str) -> bool:
        """Return True when `key` exists in this storage backend."""

    @abstractmethod
    def delete(self, key: str) -> None:
        """Remove `key` if present (used for rollback on failed registration)."""


class LocalDatasetStorage(DatasetStorage):
    """Local disk storage rooted inside a single configured directory."""

    backend_type = StorageBackend.LOCAL

    def __init__(self, base_path: Path | str) -> None:
        self.base_path = Path(base_path).resolve()
        self.base_path.mkdir(parents=True, exist_ok=True)

    def _resolve_path(self, key: str) -> Path:
        rel = validate_storage_key(key)
        candidate = (self.base_path / Path(*rel.parts)).resolve()
        try:
            candidate.relative_to(self.base_path)
        except ValueError as exc:
            raise StorageError("Storage path escapes base directory.", "invalid_storage_key") from exc
        return candidate

    def put_bytes(self, key: str, data: bytes) -> str:
        target = self._resolve_path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("xb") as handle:
                handle.write(data)
        except FileExistsError as exc:
            raise StorageError("A file already exists at that storage key.", "duplicate_key") from exc
        except OSError as exc:
            raise StorageError("Could not write file to storage.", "write_failed") from exc
        return key

    def get_bytes(self, key: str) -> bytes:
        target = self._resolve_path(key)
        try:
            return target.read_bytes()
        except FileNotFoundError as exc:
            raise StorageError("Stored file was not found.", "file_not_found") from exc
        except OSError as exc:
            raise StorageError("Could not read file from storage.", "read_failed") from exc

    def open_read(self, key: str) -> BinaryIO:
        target = self._resolve_path(key)
        try:
            return target.open("rb")
        except FileNotFoundError as exc:
            raise StorageError("Stored file was not found.", "file_not_found") from exc
        except OSError as exc:
            raise StorageError("Could not open file from storage.", "read_failed") from exc

    def exists(self, key: str) -> bool:
        return self._resolve_path(key).is_file()

    def delete(self, key: str) -> None:
        target = self._resolve_path(key)
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            raise StorageError("Could not delete file from storage.", "delete_failed") from exc


class S3DatasetStorage(DatasetStorage):
    """Amazon S3 storage using IAM roles / default credential chain and server-side encryption."""

    backend_type = StorageBackend.S3

    def __init__(
        self,
        *,
        bucket_name: str,
        region: str = "",
        dataset_prefix: str = "datasets",
        report_prefix: str = "reports",
        kms_key_id: str = "",
        timeout_seconds: int = 30,
        multipart_threshold_bytes: int = 8 * 1024 * 1024,
        client: Any | None = None,
    ) -> None:
        clean_bucket = (bucket_name or "").strip()
        if not clean_bucket:
            raise StorageError("S3 bucket configuration is missing.", "invalid_storage_config")
        self._bucket_name = clean_bucket
        self._region = (region or "").strip()
        self._dataset_prefix = normalize_s3_prefix(dataset_prefix, default="datasets")
        self._report_prefix = normalize_s3_prefix(report_prefix, default="reports")
        self._kms_key_id = (kms_key_id or "").strip()
        self._multipart_threshold = max(5 * 1024 * 1024, int(multipart_threshold_bytes))

        if client is not None:
            self._client = client
        else:
            boto_cfg = BotocoreConfig(
                connect_timeout=max(1, int(timeout_seconds)),
                read_timeout=max(1, int(timeout_seconds)),
                retries={"max_attempts": 3, "mode": "standard"},
            )
            kwargs: dict[str, Any] = {"config": boto_cfg}
            if self._region:
                kwargs["region_name"] = self._region
            self._client = boto3.client("s3", **kwargs)

    def resolve_object_key(self, key: str) -> str:
        """Map an application-relative storage key onto a validated S3 object key."""
        rel = validate_storage_key(key)
        posix_key = rel.as_posix()
        if posix_key.startswith("reports/"):
            rest = posix_key[len("reports/") :]
            return f"{self._report_prefix}/{rest}" if self._report_prefix else posix_key
        return f"{self._dataset_prefix}/{posix_key}" if self._dataset_prefix else posix_key

    def _sse_args(self) -> dict[str, str]:
        if self._kms_key_id:
            return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self._kms_key_id}
        return {"ServerSideEncryption": "AES256"}

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> str:
        object_key = self.resolve_object_key(key)
        if self._head_exists(object_key):
            raise StorageError("A file already exists at that storage key.", "duplicate_key")

        extra_args: dict[str, Any] = {**self._sse_args()}
        if content_type:
            extra_args["ContentType"] = str(content_type)[:128]
        if metadata:
            extra_args["Metadata"] = {
                str(k)[:64]: str(v)[:256] for k, v in metadata.items() if k and v is not None
            }

        try:
            if len(data) > self._multipart_threshold and hasattr(self._client, "upload_fileobj"):
                transfer_cfg = TransferConfig(
                    multipart_threshold=self._multipart_threshold,
                    multipart_chunksize=self._multipart_threshold,
                    use_threads=False,
                )
                self._client.upload_fileobj(
                    BytesIO(data),
                    self._bucket_name,
                    object_key,
                    ExtraArgs=extra_args,
                    Config=transfer_cfg,
                )
            else:
                self._client.put_object(
                    Bucket=self._bucket_name,
                    Key=object_key,
                    Body=data,
                    **extra_args,
                )
        except ClientError as exc:
            code = _client_error_code(exc)
            if code in {"PreconditionFailed", "412"}:
                raise StorageError("A file already exists at that storage key.", "duplicate_key") from exc
            logger.error("s3_put_failed key=%s error_code=%s", object_key, code)
            raise StorageError("Could not write file to object storage.", "write_failed") from exc
        except (BotoCoreError, OSError) as exc:
            logger.error("s3_put_error key=%s error_type=%s", object_key, type(exc).__name__)
            raise StorageError("Could not write file to object storage.", "write_failed") from exc
        return key

    def get_bytes(self, key: str) -> bytes:
        object_key = self.resolve_object_key(key)
        try:
            resp = self._client.get_object(Bucket=self._bucket_name, Key=object_key)
            body = resp["Body"]
            try:
                return bytes(body.read())
            finally:
                if hasattr(body, "close"):
                    body.close()
        except ClientError as exc:
            code = _client_error_code(exc)
            if code in {"NoSuchKey", "404", "NotFound"}:
                raise StorageError("Stored file was not found.", "file_not_found") from exc
            logger.error("s3_get_failed key=%s error_code=%s", object_key, code)
            raise StorageError("Could not read file from object storage.", "read_failed") from exc
        except (BotoCoreError, OSError) as exc:
            logger.error("s3_get_error key=%s error_type=%s", object_key, type(exc).__name__)
            raise StorageError("Could not read file from object storage.", "read_failed") from exc

    def open_read(self, key: str) -> BinaryIO:
        return BytesIO(self.get_bytes(key))

    def exists(self, key: str) -> bool:
        object_key = self.resolve_object_key(key)
        return self._head_exists(object_key)

    def head_metadata(self, key: str) -> dict[str, Any]:
        """Return safe object metadata without exposing bucket names or credentials."""
        object_key = self.resolve_object_key(key)
        try:
            resp = self._client.head_object(Bucket=self._bucket_name, Key=object_key)
            return {
                "storage_key": key,
                "content_length": int(resp.get("ContentLength", 0)),
                "content_type": resp.get("ContentType"),
                "server_side_encryption": resp.get("ServerSideEncryption"),
                "metadata": dict(resp.get("Metadata") or {}),
            }
        except ClientError as exc:
            code = _client_error_code(exc)
            if code in {"NoSuchKey", "404", "NotFound"}:
                raise StorageError("Stored file was not found.", "file_not_found") from exc
            logger.error("s3_head_failed key=%s error_code=%s", object_key, code)
            raise StorageError("Could not inspect file metadata in object storage.", "read_failed") from exc
        except (BotoCoreError, OSError) as exc:
            logger.error("s3_head_error key=%s error_type=%s", object_key, type(exc).__name__)
            raise StorageError("Could not inspect file metadata in object storage.", "read_failed") from exc

    def delete(self, key: str) -> None:
        object_key = self.resolve_object_key(key)
        try:
            self._client.delete_object(Bucket=self._bucket_name, Key=object_key)
        except ClientError as exc:
            code = _client_error_code(exc)
            logger.error("s3_delete_failed key=%s error_code=%s", object_key, code)
            raise StorageError("Could not delete file from object storage.", "delete_failed") from exc
        except (BotoCoreError, OSError) as exc:
            logger.error("s3_delete_error key=%s error_type=%s", object_key, type(exc).__name__)
            raise StorageError("Could not delete file from object storage.", "delete_failed") from exc

    def _head_exists(self, object_key: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket_name, Key=object_key)
            return True
        except ClientError as exc:
            code = _client_error_code(exc)
            if code in {"NoSuchKey", "404", "NotFound"}:
                return False
            logger.error("s3_exists_failed key=%s error_code=%s", object_key, code)
            raise StorageError("Could not check file existence in object storage.", "read_failed") from exc
        except (BotoCoreError, OSError) as exc:
            logger.error("s3_exists_error key=%s error_type=%s", object_key, type(exc).__name__)
            raise StorageError("Could not check file existence in object storage.", "read_failed") from exc


def _client_error_code(exc: ClientError) -> str:
    err = getattr(exc, "response", {}).get("Error", {}) if hasattr(exc, "response") else {}
    code = err.get("Code")
    if code:
        return str(code)
    meta = getattr(exc, "response", {}).get("ResponseMetadata", {}) if hasattr(exc, "response") else {}
    status = meta.get("HTTPStatusCode")
    return str(status) if status is not None else "ClientError"


def resolve_storage_backend(
    backend_type: StorageBackend,
    *,
    override: DatasetStorage | None = None,
    settings: Settings | None = None,
) -> DatasetStorage:
    """Resolve the storage backend instance for a persisted dataset or report."""
    if override is not None:
        return override
    cfg = settings or get_settings()
    if backend_type == StorageBackend.LOCAL:
        return LocalDatasetStorage(cfg.storage_local_path)
    if backend_type == StorageBackend.S3:
        bucket = cfg.resolved_s3_bucket
        if not bucket:
            raise StorageError("S3 storage backend requires S3_BUCKET_NAME or AWS_S3_BUCKET.", "unsupported_storage")
        return S3DatasetStorage(
            bucket_name=bucket,
            region=cfg.aws_region,
            dataset_prefix=cfg.s3_dataset_prefix,
            report_prefix=cfg.s3_report_prefix,
            kms_key_id=cfg.s3_kms_key_id,
            timeout_seconds=cfg.s3_request_timeout_seconds,
            multipart_threshold_bytes=cfg.s3_multipart_threshold_mb * 1024 * 1024,
        )
    raise StorageError(f"Storage backend '{backend_type.value}' is unsupported.", "unsupported_storage")


def get_storage(settings: Settings | None = None) -> DatasetStorage:
    """Build the configured dataset/report storage backend."""
    cfg = settings or get_settings()
    return resolve_storage_backend(StorageBackend(cfg.storage_backend), settings=cfg)
