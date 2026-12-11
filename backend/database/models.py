"""
Relational schema for the application database.

Airflow keeps its own metadata in the separate `airflow` database.
Large uploaded files are stored outside PostgreSQL; these tables keep
identifiers, configuration, and results.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base

EMBEDDING_DIMENSIONS = 1536


def _pg_enum(enum_cls: type[enum.Enum], name: str) -> Enum:
    return Enum(
        enum_cls,
        name=name,
        native_enum=True,
        values_callable=lambda members: [member.value for member in members],
    )


class UserRole(str, enum.Enum):
    ADMIN = "admin"
    DATA_ANALYST = "data_analyst"
    DATA_ENGINEER = "data_engineer"


class DatasetStatus(str, enum.Enum):
    UPLOADED = "uploaded"
    PROFILING = "profiling"
    VALIDATED = "validated"
    CLEANED = "cleaned"
    FAILED = "failed"
    READY = "ready"


class DatasetFormat(str, enum.Enum):
    CSV = "csv"
    XLSX = "xlsx"
    JSON = "json"


class StorageBackend(str, enum.Enum):
    LOCAL = "local"
    S3 = "s3"


class VersionKind(str, enum.Enum):
    ORIGINAL = "original"
    CLEANED = "cleaned"


class QualityDimension(str, enum.Enum):
    COMPLETENESS = "completeness"
    UNIQUENESS = "uniqueness"
    VALIDITY = "validity"
    CONSISTENCY = "consistency"
    ACCURACY = "accuracy"
    TIMELINESS = "timeliness"


class RuleSeverity(str, enum.Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class CheckStatus(str, enum.Enum):
    PASSED = "passed"
    FAILED = "failed"
    WARNING = "warning"
    SKIPPED = "skipped"
    UNAVAILABLE = "unavailable"


class RunStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AnomalyMethod(str, enum.Enum):
    ZSCORE = "zscore"
    IQR = "iqr"
    ISOLATION_FOREST = "isolation_forest"
    MOVING_AVERAGE = "moving_average"
    MISSING_SPIKE = "missing_spike"
    ROW_COUNT = "row_count"
    SCHEMA_CHANGE = "schema_change"
    DISTRIBUTION_SHIFT = "distribution_shift"
    NEW_CATEGORY = "new_category"


class AnomalySeverity(str, enum.Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class PipelineBusinessStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    PARTIAL = "partial"


class TaskStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"
    UP_FOR_RETRY = "up_for_retry"


class LogLevel(str, enum.Enum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class MessageRole(str, enum.Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class NotificationLevel(str, enum.Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class AccessPermission(str, enum.Enum):
    READ = "read"
    WRITE = "write"


class DocumentSource(str, enum.Enum):
    DATA_DICTIONARY = "data_dictionary"
    DATASET_DOCUMENTATION = "dataset_documentation"
    VALIDATION_RULE = "validation_rule"
    PIPELINE = "pipeline"
    TROUBLESHOOTING = "troubleshooting"
    BUSINESS_DEFINITION = "business_definition"


class ReportType(str, enum.Enum):
    DATASET_PROFILING = "dataset_profiling"
    DATA_QUALITY = "data_quality"
    DATA_CLEANING = "data_cleaning"
    BUSINESS_ANALYTICS = "business_analytics"
    ANOMALY_DETECTION = "anomaly_detection"
    PIPELINE_EXECUTION = "pipeline_execution"
    COMPREHENSIVE_DATASET = "comprehensive_dataset"


class ReportStatus(str, enum.Enum):
    GENERATING = "generating"
    READY = "ready"
    FAILED = "failed"
    EXPIRED = "expired"


class ReportFormat(str, enum.Enum):
    PDF = "pdf"
    CSV = "csv"


USER_ROLE = _pg_enum(UserRole, "user_role")
DATASET_STATUS = _pg_enum(DatasetStatus, "dataset_status")
DATASET_FORMAT = _pg_enum(DatasetFormat, "dataset_format")
STORAGE_BACKEND = _pg_enum(StorageBackend, "storage_backend")
VERSION_KIND = _pg_enum(VersionKind, "version_kind")
QUALITY_DIMENSION = _pg_enum(QualityDimension, "quality_dimension")
RULE_SEVERITY = _pg_enum(RuleSeverity, "rule_severity")
CHECK_STATUS = _pg_enum(CheckStatus, "check_status")
RUN_STATUS = _pg_enum(RunStatus, "run_status")
ANOMALY_METHOD = _pg_enum(AnomalyMethod, "anomaly_method")
ANOMALY_SEVERITY = _pg_enum(AnomalySeverity, "anomaly_severity")
PIPELINE_BUSINESS_STATUS = _pg_enum(PipelineBusinessStatus, "pipeline_business_status")
TASK_STATUS = _pg_enum(TaskStatus, "task_status")
LOG_LEVEL = _pg_enum(LogLevel, "log_level")
MESSAGE_ROLE = _pg_enum(MessageRole, "message_role")
NOTIFICATION_LEVEL = _pg_enum(NotificationLevel, "notification_level")
ACCESS_PERMISSION = _pg_enum(AccessPermission, "access_permission")
DOCUMENT_SOURCE = _pg_enum(DocumentSource, "document_source")
REPORT_TYPE = _pg_enum(ReportType, "report_type")
REPORT_STATUS = _pg_enum(ReportStatus, "report_status")
REPORT_FORMAT = _pg_enum(ReportFormat, "report_format")


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TimestampMixin(CreatedAtMixin):
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[UserRole] = mapped_column(USER_ROLE, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    sessions: Mapped[list[UserSession]] = relationship(back_populates="user")
    datasets: Mapped[list[Dataset]] = relationship(back_populates="owner")


class UserSession(CreatedAtMixin, Base):
    __tablename__ = "user_sessions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="sessions")


class LoginAttempt(CreatedAtMixin, Base):
    __tablename__ = "login_attempts"
    __table_args__ = (Index("ix_login_attempts_email_created", "email", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    succeeded: Mapped[bool] = mapped_column(Boolean, nullable=False)


class Dataset(TimestampMixin, Base):
    """Dataset registration. `storage_key` is generated by the application, never by the client path."""

    __tablename__ = "datasets"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_format: Mapped[DatasetFormat] = mapped_column(DATASET_FORMAT, nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    storage_backend: Mapped[StorageBackend] = mapped_column(STORAGE_BACKEND, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    status: Mapped[DatasetStatus] = mapped_column(
        DATASET_STATUS, nullable=False, server_default=DatasetStatus.UPLOADED.value
    )
    schema_fingerprint: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (CheckConstraint("file_size_bytes >= 0", name="file_size_nonnegative"),)

    owner: Mapped[User] = relationship(back_populates="datasets")
    versions: Mapped[list[DatasetVersion]] = relationship(back_populates="dataset")


class DatasetAccess(CreatedAtMixin, Base):
    __tablename__ = "dataset_access"
    __table_args__ = (Index("uq_dataset_access_dataset_user", "dataset_id", "user_id", unique=True),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    permission: Mapped[AccessPermission] = mapped_column(ACCESS_PERMISSION, nullable=False)


class DatasetVersion(CreatedAtMixin, Base):
    __tablename__ = "dataset_versions"
    __table_args__ = (
        Index("uq_dataset_versions_number", "dataset_id", "version_number", unique=True),
        CheckConstraint("version_number >= 1", name="version_number_positive"),
        CheckConstraint("row_count IS NULL OR row_count >= 0", name="row_count_nonnegative"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[VersionKind] = mapped_column(VERSION_KIND, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    parent_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="SET NULL")
    )
    row_count: Mapped[int | None] = mapped_column(Integer)
    column_count: Mapped[int | None] = mapped_column(Integer)
    config_json: Mapped[dict | None] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))

    dataset: Mapped[Dataset] = relationship(back_populates="versions")


class DatasetColumn(CreatedAtMixin, Base):
    __tablename__ = "dataset_columns"
    __table_args__ = (
        Index("uq_dataset_columns_position", "version_id", "position", unique=True),
        Index("uq_dataset_columns_name", "version_id", "name", unique=True),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    inferred_type: Mapped[str] = mapped_column(String(64), nullable=False)


class ProfilingSnapshot(CreatedAtMixin, Base):
    __tablename__ = "profiling_snapshots"

    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="CASCADE"), nullable=False
    )
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline_runs.id", ondelete="SET NULL")
    )
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    column_count: Mapped[int] = mapped_column(Integer, nullable=False)
    duplicate_row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    profile_json: Mapped[dict] = mapped_column(JSONB, nullable=False)


class ValidationRule(TimestampMixin, Base):
    __tablename__ = "validation_rules"
    __table_args__ = (CheckConstraint("weight > 0 AND weight <= 100", name="weight_range"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), index=True
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    dimension: Mapped[QualityDimension] = mapped_column(QUALITY_DIMENSION, nullable=False)
    rule_type: Mapped[str] = mapped_column(String(64), nullable=False)
    column_name: Mapped[str | None] = mapped_column(String(255))
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    severity: Mapped[RuleSeverity] = mapped_column(RULE_SEVERITY, nullable=False)
    weight: Mapped[float] = mapped_column(Numeric(6, 2), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


class ValidationRun(CreatedAtMixin, Base):
    __tablename__ = "validation_runs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="CASCADE"), nullable=False
    )
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline_runs.id", ondelete="SET NULL")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    status: Mapped[RunStatus] = mapped_column(RUN_STATUS, nullable=False)
    quality_score: Mapped[float | None] = mapped_column(Numeric(6, 2))
    has_critical_failure: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    passed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    warning_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    unavailable_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    summary_json: Mapped[dict | None] = mapped_column(JSONB)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ValidationResult(CreatedAtMixin, Base):
    __tablename__ = "validation_results"

    id: Mapped[uuid.UUID] = _uuid_pk()
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("validation_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("validation_rules.id", ondelete="SET NULL")
    )
    rule_name: Mapped[str] = mapped_column(String(200), nullable=False)
    dimension: Mapped[QualityDimension] = mapped_column(QUALITY_DIMENSION, nullable=False)
    severity: Mapped[RuleSeverity] = mapped_column(RULE_SEVERITY, nullable=False)
    weight: Mapped[float] = mapped_column(Numeric(6, 2), nullable=False)
    status: Mapped[CheckStatus] = mapped_column(CHECK_STATUS, nullable=False)
    failed_row_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    details_json: Mapped[dict | None] = mapped_column(JSONB)


class CleaningRun(CreatedAtMixin, Base):
    __tablename__ = "cleaning_runs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="RESTRICT"), nullable=False
    )
    output_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="SET NULL")
    )
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline_runs.id", ondelete="SET NULL")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    status: Mapped[RunStatus] = mapped_column(RUN_STATUS, nullable=False)
    approved: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    rows_in: Mapped[int | None] = mapped_column(Integer)
    rows_out: Mapped[int | None] = mapped_column(Integer)
    rows_removed: Mapped[int | None] = mapped_column(Integer)
    rows_modified: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CleaningOperation(CreatedAtMixin, Base):
    __tablename__ = "cleaning_operations"
    __table_args__ = (CheckConstraint("sequence >= 1", name="sequence_positive"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    cleaning_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("cleaning_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    operation_type: Mapped[str] = mapped_column(String(64), nullable=False)
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    rows_affected: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[RunStatus] = mapped_column(RUN_STATUS, nullable=False)


class AnalyticsRun(CreatedAtMixin, Base):
    __tablename__ = "analytics_runs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="CASCADE"), nullable=False
    )
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline_runs.id", ondelete="SET NULL")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    status: Mapped[RunStatus] = mapped_column(RUN_STATUS, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AnalyticsResult(CreatedAtMixin, Base):
    __tablename__ = "analytics_results"
    __table_args__ = (Index("ix_analytics_results_run_metric", "run_id", "metric_key"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("analytics_runs.id", ondelete="CASCADE"), nullable=False
    )
    metric_key: Mapped[str] = mapped_column(String(120), nullable=False)
    metric_json: Mapped[dict] = mapped_column(JSONB, nullable=False)


class AnomalyRun(CreatedAtMixin, Base):
    """Persisted anomaly detection execution configuration and summary."""

    __tablename__ = "anomaly_runs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="SET NULL")
    )
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline_runs.id", ondelete="SET NULL")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    status: Mapped[RunStatus] = mapped_column(RUN_STATUS, nullable=False)
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    summary_json: Mapped[dict | None] = mapped_column(JSONB)
    anomaly_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Anomaly(CreatedAtMixin, Base):
    """A statistical outlier is not automatically classified as a data error."""

    __tablename__ = "anomalies"

    id: Mapped[uuid.UUID] = _uuid_pk()
    anomaly_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("anomaly_runs.id", ondelete="CASCADE"), index=True
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="SET NULL")
    )
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline_runs.id", ondelete="SET NULL")
    )
    column_name: Mapped[str | None] = mapped_column(String(255))
    method: Mapped[AnomalyMethod] = mapped_column(ANOMALY_METHOD, nullable=False)
    observed_value: Mapped[str | None] = mapped_column(Text)
    expected_json: Mapped[dict | None] = mapped_column(JSONB)
    anomaly_score: Mapped[float | None] = mapped_column(Numeric(12, 6))
    severity: Mapped[AnomalySeverity] = mapped_column(ANOMALY_SEVERITY, nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    is_data_error: Mapped[bool | None] = mapped_column(Boolean)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Pipeline(TimestampMixin, Base):
    __tablename__ = "pipelines"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), index=True
    )
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    schedule: Mapped[str | None] = mapped_column(String(120))
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    is_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


class PipelineRun(CreatedAtMixin, Base):
    __tablename__ = "pipeline_runs"
    __table_args__ = (
        Index("ix_pipeline_runs_dataset_status", "dataset_id", "business_status"),
        Index(
            "uq_pipeline_runs_airflow_identity",
            "airflow_dag_id",
            "airflow_dag_run_id",
            unique=True,
            postgresql_where=text("airflow_dag_run_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    pipeline_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pipelines.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("dataset_versions.id", ondelete="SET NULL")
    )
    airflow_dag_id: Mapped[str | None] = mapped_column(String(250))
    airflow_dag_run_id: Mapped[str | None] = mapped_column(String(250))
    business_status: Mapped[PipelineBusinessStatus] = mapped_column(
        PIPELINE_BUSINESS_STATUS, nullable=False
    )
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    summary_json: Mapped[dict | None] = mapped_column(JSONB)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None] = mapped_column(Text)


class PipelineTaskRun(CreatedAtMixin, Base):
    __tablename__ = "pipeline_task_runs"
    __table_args__ = (CheckConstraint("try_number >= 1", name="try_number_positive"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    pipeline_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pipeline_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    task_id: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[TaskStatus] = mapped_column(TASK_STATUS, nullable=False)
    try_number: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None] = mapped_column(Text)


class PipelineLog(CreatedAtMixin, Base):
    __tablename__ = "pipeline_logs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    pipeline_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pipeline_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    task_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline_task_runs.id", ondelete="CASCADE")
    )
    level: Mapped[LogLevel] = mapped_column(LOG_LEVEL, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)


class Document(TimestampMixin, Base):
    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = _uuid_pk()
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    source_type: Mapped[DocumentSource] = mapped_column(DOCUMENT_SOURCE, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("datasets.id", ondelete="SET NULL"), index=True
    )


class DocumentChunk(CreatedAtMixin, Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        Index("uq_document_chunks_position", "document_id", "chunk_index", unique=True),
        Index(
            "ix_document_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        CheckConstraint("chunk_index >= 0", name="chunk_index_nonnegative"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIMENSIONS))
    token_count: Mapped[int | None] = mapped_column(Integer)


class AiConversation(TimestampMixin, Base):
    __tablename__ = "ai_conversations"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)


class AiMessage(CreatedAtMixin, Base):
    __tablename__ = "ai_messages"

    id: Mapped[uuid.UUID] = _uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ai_conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[MessageRole] = mapped_column(MESSAGE_ROLE, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[dict | None] = mapped_column(JSONB)


class Notification(CreatedAtMixin, Base):
    __tablename__ = "notifications"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    level: Mapped[NotificationLevel] = mapped_column(NOTIFICATION_LEVEL, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


class Report(CreatedAtMixin, Base):
    """Persisted metadata and storage reference for generated PDF/CSV reports."""

    __tablename__ = "reports"
    __table_args__ = (
        CheckConstraint("file_size_bytes >= 0", name="report_file_size_nonnegative"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("datasets.id", ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    report_type: Mapped[ReportType] = mapped_column(REPORT_TYPE, nullable=False)
    status: Mapped[ReportStatus] = mapped_column(REPORT_STATUS, nullable=False)
    export_format: Mapped[ReportFormat] = mapped_column(REPORT_FORMAT, nullable=False)
    storage_backend: Mapped[StorageBackend] = mapped_column(STORAGE_BACKEND, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    source_refs_json: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    summary_json: Mapped[dict | None] = mapped_column(JSONB)
    file_size_bytes: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
