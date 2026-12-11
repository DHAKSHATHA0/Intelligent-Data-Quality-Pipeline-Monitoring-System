"""Tables the application migration must create. Alembic's version table is separate."""

from __future__ import annotations

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "users",
        "user_sessions",
        "login_attempts",
        "datasets",
        "dataset_access",
        "dataset_versions",
        "dataset_columns",
        "profiling_snapshots",
        "validation_rules",
        "validation_runs",
        "validation_results",
        "cleaning_runs",
        "cleaning_operations",
        "analytics_runs",
        "analytics_results",
        "anomaly_runs",
        "anomalies",
        "pipelines",
        "pipeline_runs",
        "pipeline_task_runs",
        "pipeline_logs",
        "documents",
        "document_chunks",
        "ai_conversations",
        "ai_messages",
        "notifications",
        "reports",
    }
)
