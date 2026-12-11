"""Unit tests for Phase 12 S3DatasetStorage, production security, log redaction, and Terraform hygiene."""

from __future__ import annotations

import io
import logging
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import BotoCoreError, ClientError

from backend.core.config import Settings
from backend.core.logging import JsonFormatter, redact_log_message
from backend.database.models import StorageBackend
from backend.ingestion.storage import S3DatasetStorage, resolve_storage_backend
from backend.monitoring.exporter import create_exporter_app
from backend.services.errors import StorageError


class FakeS3Client:
    """In-memory boto3-compatible S3 stub enforcing non-overwrite and error behavior."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.put_calls: int = 0
        self.multipart_calls: int = 0
        self.fail_code: str | None = None

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if self.fail_code:
            raise ClientError({"Error": {"Code": self.fail_code, "Message": "Forced error"}}, "HeadObject")
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return {
            "ContentLength": len(obj["Body"]),
            "ContentType": obj.get("ContentType"),
            "ServerSideEncryption": obj.get("ServerSideEncryption"),
            "Metadata": obj.get("Metadata", {}),
        }

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **kwargs: Any) -> dict[str, Any]:
        if self.fail_code:
            raise ClientError({"Error": {"Code": self.fail_code, "Message": "Forced error"}}, "PutObject")
        self.put_calls += 1
        self.objects[(Bucket, Key)] = {
            "Body": bytes(Body),
            "ContentType": kwargs.get("ContentType"),
            "ServerSideEncryption": kwargs.get("ServerSideEncryption"),
            "SSEKMSKeyId": kwargs.get("SSEKMSKeyId"),
            "Metadata": kwargs.get("Metadata", {}),
        }
        return {"ETag": '"fake-etag"'}

    def upload_fileobj(
        self,
        fileobj: Any,
        Bucket: str,
        Key: str,
        *,
        ExtraArgs: dict[str, Any] | None = None,
        Config: Any = None,
    ) -> None:
        if self.fail_code:
            raise BotoCoreError()
        self.multipart_calls += 1
        data = fileobj.read()
        self.objects[(Bucket, Key)] = {
            "Body": bytes(data),
            **(ExtraArgs or {}),
        }

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if self.fail_code:
            raise ClientError({"Error": {"Code": self.fail_code, "Message": "Forced error"}}, "GetObject")
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Not Found"}}, "GetObject")
        return {"Body": io.BytesIO(obj["Body"])}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if self.fail_code:
            raise ClientError({"Error": {"Code": self.fail_code, "Message": "Forced error"}}, "DeleteObject")
        self.objects.pop((Bucket, Key), None)
        return {}


def test_s3_storage_crud_encryption_prefixes_and_no_overwrite() -> None:
    fake = FakeS3Client()
    s3 = S3DatasetStorage(
        bucket_name="private-idq-bucket",
        region="us-east-1",
        dataset_prefix="datasets",
        report_prefix="reports",
        kms_key_id="",
        multipart_threshold_bytes=5 * 1024 * 1024,
        client=fake,
    )

    ds_key = f"raw/{uuid.uuid4()}/v1_abc123_sales.csv"
    rep_key = f"reports/{uuid.uuid4()}/rep1_abc_summary.pdf"

    assert s3.resolve_object_key(ds_key).startswith("datasets/raw/")
    assert s3.resolve_object_key(rep_key).startswith("reports/")
    assert not s3.resolve_object_key(rep_key).startswith("reports/reports/")

    assert not s3.exists(ds_key)
    s3.put_bytes(ds_key, b"id,val\n1,10\n", content_type="text/csv", metadata={"dataset": "sales"})
    assert fake.put_calls == 1
    assert s3.exists(ds_key)
    assert s3.get_bytes(ds_key) == b"id,val\n1,10\n"
    with s3.open_read(ds_key) as stream:
        assert stream.read() == b"id,val\n1,10\n"

    meta = s3.head_metadata(ds_key)
    assert meta["server_side_encryption"] == "AES256"
    assert meta["content_type"] == "text/csv"
    assert "private-idq-bucket" not in str(meta)

    # No silent overwrite
    with pytest.raises(StorageError, match="already exists") as exc_info:
        s3.put_bytes(ds_key, b"overwrite")
    assert exc_info.value.code == "duplicate_key"

    # Multipart used strictly above threshold
    large_key = f"raw/{uuid.uuid4()}/v1_big.csv"
    large_payload = b"x" * (5 * 1024 * 1024 + 128)
    s3.put_bytes(large_key, large_payload)
    assert fake.multipart_calls == 1
    assert s3.get_bytes(large_key) == large_payload

    # Delete removes object cleanly
    s3.delete(ds_key)
    assert not s3.exists(ds_key)
    with pytest.raises(StorageError) as missing_exc:
        s3.get_bytes(ds_key)
    assert missing_exc.value.code == "file_not_found"


def test_s3_storage_key_traversal_and_error_redaction() -> None:
    fake = FakeS3Client()
    s3 = S3DatasetStorage(
        bucket_name="top-secret-bucket-name",
        region="us-east-1",
        kms_key_id="arn:aws:kms:us-east-1:123456789012:key/test",
        client=fake,
    )

    for bad_key in ("", "../escape.csv", "/abs/path.csv", "a\\b.csv", "C:/win.csv", "ok/..\x00"):
        with pytest.raises(StorageError):
            s3.put_bytes(bad_key, b"x")
        with pytest.raises(StorageError):
            s3.exists(bad_key)

    # KMS header configured when kms_key_id provided
    s3.put_bytes("raw/d1/file.csv", b"a,b\n1,2\n")
    stored = fake.objects[("top-secret-bucket-name", "datasets/raw/d1/file.csv")]
    assert stored["ServerSideEncryption"] == "aws:kms"
    assert stored["SSEKMSKeyId"].startswith("arn:aws:kms:")

    # AccessDenied / unexpected S3 error never leaks bucket name to caller
    fake.fail_code = "AccessDenied"
    with pytest.raises(StorageError) as err:
        s3.get_bytes("raw/d1/file.csv")
    assert err.value.code == "read_failed"
    assert "top-secret-bucket-name" not in str(err.value)


def test_production_config_validation_and_s3_resolution() -> None:
    with pytest.raises(RuntimeError, match="S3_BUCKET_NAME"):
        Settings(
            app_env="production",
            secret_key="a" * 36,
            password_rounds=12,
            database_url="postgresql+psycopg://idq:strong-prod-pass@rds.internal:5432/idq_app",
            airflow_password="strong-airflow-pass",
            storage_backend="s3",
            aws_region="us-east-1",
            s3_bucket_name="",
        ).validate_for_runtime()

    with pytest.raises(RuntimeError, match="AWS_REGION"):
        Settings(
            app_env="production",
            secret_key="a" * 36,
            password_rounds=12,
            database_url="postgresql+psycopg://idq:strong-prod-pass@rds.internal:5432/idq_app",
            airflow_password="strong-airflow-pass",
            storage_backend="s3",
            s3_bucket_name="my-idq-bucket",
            aws_region="",
        ).validate_for_runtime()

    with pytest.raises(RuntimeError, match="AIRFLOW_PASSWORD"):
        Settings(
            app_env="production",
            secret_key="a" * 36,
            password_rounds=12,
            database_url="postgresql+psycopg://idq:strong-prod-pass@rds.internal:5432/idq_app",
            airflow_password="airflow_dev_password",
            storage_backend="local",
        ).validate_for_runtime()

    valid = Settings(
        app_env="production",
        secret_key="a" * 36,
        password_rounds=12,
        database_url="postgresql+psycopg://idq:strong-prod-pass@rds.internal:5432/idq_app",
        airflow_password="strong-airflow-pass",
        storage_backend="s3",
        s3_bucket_name="idq-prod-bucket",
        aws_region="us-east-1",
    )
    valid.validate_for_runtime()
    resolved = resolve_storage_backend(StorageBackend.S3, settings=valid)
    assert isinstance(resolved, S3DatasetStorage)


def test_structured_logging_redacts_secrets_and_readiness_probe() -> None:
    raw = (
        "connect postgresql+psycopg://idq:supersecretpw@db:5432/idq_app "
        "openai=sk-secret1234567890aws key=AKIAIOSFODNN7EXAMPLE Bearer abcdef12345"
    )
    scrubbed = redact_log_message(raw)
    assert "supersecretpw" not in scrubbed
    assert "sk-secret1234567890" not in scrubbed
    assert "AKIAIOSFODNN7EXAMPLE" not in scrubbed
    assert "abcdef12345" not in scrubbed

    rec = logging.LogRecord("idq.test", logging.INFO, __file__, 1, raw, (), None)
    formatted = JsonFormatter().format(rec)
    assert "supersecretpw" not in formatted
    assert '"service":' in formatted

    statuses: list[str] = []

    def _start(status: str, _headers: list[tuple[str, str]]) -> None:
        statuses.append(status)

    unready_app = create_exporter_app(readiness_checker=lambda: (False, {"status": "not_ready", "database": "unavailable"}))
    body = b"".join(unready_app({"PATH_INFO": "/ready", "REQUEST_METHOD": "GET"}, _start))
    assert statuses[-1] == "503 Service Unavailable"
    assert b"not_ready" in body

    ready_app = create_exporter_app(readiness_checker=lambda: (True, {"status": "ready", "database": "connected"}))
    body_ok = b"".join(ready_app({"PATH_INFO": "/ready", "REQUEST_METHOD": "GET"}, _start))
    assert statuses[-1] == "200 OK"
    assert b'"ready"' in body_ok


def test_terraform_iac_security_and_no_hardcoded_secrets() -> None:
    tf_dir = Path("infra/terraform")
    required_files = {
        "versions.tf",
        "variables.tf",
        "locals.tf",
        "network.tf",
        "security.tf",
        "ecr.tf",
        "s3.tf",
        "rds.tf",
        "secrets.tf",
        "iam.tf",
        "cloudwatch.tf",
        "alb.tf",
        "ecs.tf",
        "outputs.tf",
        "terraform.tfvars.example",
    }
    present = {p.name for p in tf_dir.iterdir() if p.is_file()}
    assert required_files.issubset(present)

    combined = "\n".join(p.read_text(encoding="utf-8") for p in sorted(tf_dir.glob("*.tf")))
    assert not re.search(r"(AKIA|ASIA)[0-9A-Z]{16}", combined)
    assert "idq_dev_password" not in combined
    assert re.search(r"block_public_acls\s*=\s*true", combined)
    assert re.search(r"publicly_accessible\s*=\s*false", combined)
    assert re.search(r"manage_master_user_password\s*=\s*true", combined)
    assert '"s3:GetObject"' in combined
    assert not re.search(r'actions\s*=\s*\["\*"\]', combined)
