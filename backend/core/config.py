"""Application settings loaded from the environment and an optional .env file."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET = "dev-only-change-me"
DEV_PASSWORD_MARK = "idq_dev_password"


class Settings(BaseSettings):
    """Runtime configuration. Production startup rejects local secrets."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    service_name: str = "idq-app"
    database_url: str = "postgresql+psycopg://idq:idq_dev_password@localhost:5433/idq_app"
    test_database_url: str = "postgresql+psycopg://idq:idq_dev_password@localhost:5433/idq_test"
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout_seconds: int = 30
    db_pool_recycle_seconds: int = 1800
    db_connect_timeout_seconds: int = 5
    secret_key: str = DEV_SECRET
    session_ttl_hours: int = 12
    log_level: str = "INFO"
    password_rounds: int = 12
    login_max_failures: int = 8
    login_window_minutes: int = 15
    allow_registration: bool = True
    storage_backend: str = "local"
    storage_local_path: str = "storage"
    max_upload_size_mb: int = 50
    sql_query_timeout_ms: int = 5000
    sql_max_rows: int = 500
    airflow_base_url: str = "http://localhost:8080"
    airflow_username: str = "airflow"
    airflow_password: str = "airflow_dev_password"
    airflow_dag_id: str = "data_quality_pipeline"
    airflow_request_timeout_seconds: int = 10
    metrics_exporter_host: str = "0.0.0.0"
    metrics_exporter_port: int = 9108
    openai_api_key: str = ""
    openai_chat_model: str = "gpt-4o-mini"
    openai_embedding_model: str = "text-embedding-3-small"
    openai_request_timeout_seconds: int = 30
    aws_region: str = ""
    aws_s3_bucket: str = ""
    s3_bucket_name: str = ""
    s3_dataset_prefix: str = "datasets"
    s3_report_prefix: str = "reports"
    s3_kms_key_id: str = ""
    s3_request_timeout_seconds: int = 30
    s3_multipart_threshold_mb: int = 8

    @field_validator("app_env")
    @classmethod
    def normalize_env(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"development", "test", "production"}:
            raise ValueError("APP_ENV must be development, test, or production.")
        return normalized

    @field_validator("password_rounds")
    @classmethod
    def validate_rounds(cls, value: int) -> int:
        if value < 4 or value > 16:
            raise ValueError("PASSWORD_ROUNDS must be between 4 and 16.")
        return value

    @field_validator(
        "session_ttl_hours",
        "login_max_failures",
        "login_window_minutes",
        "max_upload_size_mb",
        "sql_query_timeout_ms",
        "sql_max_rows",
        "openai_request_timeout_seconds",
        "db_pool_size",
        "db_pool_timeout_seconds",
        "db_pool_recycle_seconds",
        "db_connect_timeout_seconds",
        "airflow_request_timeout_seconds",
        "s3_request_timeout_seconds",
        "s3_multipart_threshold_mb",
    )
    @classmethod
    def validate_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("Session, login, upload, pool, timeout, and SQL limits must be at least 1.")
        return value

    @field_validator("db_max_overflow")
    @classmethod
    def validate_nonnegative(cls, value: int) -> int:
        if value < 0:
            raise ValueError("DB_MAX_OVERFLOW cannot be negative.")
        return value

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def resolved_s3_bucket(self) -> str:
        return (self.s3_bucket_name or self.aws_s3_bucket).strip()

    @field_validator("storage_backend")
    @classmethod
    def validate_storage(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"local", "s3"}:
            raise ValueError("STORAGE_BACKEND must be local or s3.")
        return normalized

    def validate_for_runtime(self) -> None:
        """Refuse to boot production with development credentials or incomplete S3 config."""
        if self.app_env != "production":
            return
        if self.secret_key == DEV_SECRET or len(self.secret_key) < 32:
            raise RuntimeError("Production requires SECRET_KEY of at least 32 characters.")
        if not self.database_url.strip() or DEV_PASSWORD_MARK in self.database_url:
            raise RuntimeError("Production is using an invalid or local development database password.")
        if self.password_rounds < 12:
            raise RuntimeError("Production password hashing must use at least 12 bcrypt rounds.")
        if self.airflow_base_url.strip() and (
            not self.airflow_password.strip() or self.airflow_password == "airflow_dev_password"
        ):
            raise RuntimeError("Production requires a non-default AIRFLOW_PASSWORD.")
        if self.storage_backend == "s3":
            if not self.resolved_s3_bucket:
                raise RuntimeError("S3 storage requires S3_BUCKET_NAME or AWS_S3_BUCKET.")
            if not self.aws_region.strip():
                raise RuntimeError("S3 storage requires AWS_REGION.")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
