# Object & File Storage Architecture

IDQ stores uploaded raw datasets (`raw/`), cleaned dataset versions (`processed/`), and generated PDF/CSV reports (`reports/`) outside PostgreSQL behind the `DatasetStorage` abstract base class in [backend/ingestion/storage.py](../backend/ingestion/storage.py).

## Backends

| Backend | Class | Selection (`STORAGE_BACKEND`) | Use Case |
| --- | --- | --- | --- |
| Local Filesystem | `LocalDatasetStorage` | `local` | Local `.venv` development, `pytest`, and Docker Compose (`app_storage` volume at `/app/storage`). |
| Amazon S3 | `S3DatasetStorage` | `s3` | AWS ECS/EC2 production deployment using `boto3` and IAM task roles. |

All services (`dataset_service`, `profiling_service`, `quality_service`, `cleaning_service`, `analytics_service`, `anomaly_service`, `report_service`, `task_runner`) resolve storage via the shared `resolve_storage_backend(record.storage_backend, ...)` helper so existing `local` and `s3` records are handled consistently.

## Key Layout & Safety Guarantees

- **Dataset keys**: `raw/<dataset_id>/v<version>_<unique>_<safe_filename>` and `processed/<dataset_id>/v<version>_<unique>_<safe_filename>`.
- **Report keys**: `reports/<owner_id>/<report_id>_<unique>_<safe_filename>`.
- In S3 mode (`S3DatasetStorage.resolve_object_key`):
  - Dataset keys map under `s3://<S3_BUCKET_NAME>/<S3_DATASET_PREFIX>/...` (default prefix `datasets`).
  - Report keys map under `s3://<S3_BUCKET_NAME>/<S3_REPORT_PREFIX>/...` (default prefix `reports`).
- **Path Traversal Guard**: `validate_storage_key` rejects empty keys, null bytes, backslashes, leading slashes, Windows drive prefixes, control characters, `.` and `..`.
- **No Silent Overwrites**: Both `LocalDatasetStorage` (`open("xb")`) and `S3DatasetStorage` (`head_object` precondition before `put_object` / multipart `upload_fileobj`) fail with `StorageError("duplicate_key")` rather than overwriting existing immutable version artifacts.
- **Encryption**: `S3DatasetStorage` configures `ServerSideEncryption="AES256"` (or `aws:kms` when `S3_KMS_KEY_ID` is provided). Terraform enforces public access block, TLS-only transport, versioning, and report lifecycle expiration.
- **Authorization**: Every dataset and report download revalidates `user_can_read_dataset` (and strict `Report.owner_id == actor.id` for reports) before reading bytes from storage. Error messages never leak bucket names or server filesystem paths.
