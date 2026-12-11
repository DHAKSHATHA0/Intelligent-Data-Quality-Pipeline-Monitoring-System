"""Application service for EDA, KPI runs, safe read-only SQL execution, and analytics history."""

from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pandas as pd
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend.analytics.eda import (
    FilterSpec,
    apply_filters,
    compute_eda,
    compute_groupby,
    compute_time_trend,
)
from backend.analytics.kpi import ColumnMapping, CustomKpiSpec, calculate_kpis
from backend.analytics.sql_guard import validate_readonly_sql
from backend.core.config import get_settings
from backend.database.models import (
    AnalyticsResult,
    AnalyticsRun,
    Dataset,
    DatasetVersion,
    ProfilingSnapshot,
    RunStatus,
    StorageBackend,
)
from backend.ingestion.readers import load_dataframe_from_bytes
from backend.ingestion.storage import DatasetStorage, resolve_storage_backend
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset
from backend.services.errors import AnalyticsError, PermissionDenied, StorageError

logger = logging.getLogger(__name__)
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class AnalyticsRunSummary:
    id: uuid.UUID
    dataset_id: uuid.UUID
    version_id: uuid.UUID
    version_number: int
    pipeline_run_id: uuid.UUID | None
    status: RunStatus
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class AnalyticsRunDetail:
    summary: AnalyticsRunSummary
    metrics: dict[str, Any]


@dataclass(frozen=True)
class SqlExecutionResult:
    normalized_sql: str
    applied_limit: int
    columns: tuple[str, ...]
    rows: list[dict[str, Any]]
    row_count: int
    duration_ms: float


def run_analytics(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None = None,
    pipeline_run_id: uuid.UUID | None = None,
    filters: FilterSpec | None = None,
    mapping: ColumnMapping | None = None,
    custom_kpis: list[CustomKpiSpec] | None = None,
    groupby_config: dict[str, Any] | None = None,
    trend_config: dict[str, Any] | None = None,
    storage: DatasetStorage | None = None,
) -> AnalyticsRunDetail:
    """Run EDA and KPI analytics on an authorized dataset version and persist results."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    version = _resolve_version(session, dataset.id, version_id=version_id)
    df = _load_version_dataframe(dataset, version, storage=storage)
    filtered_df = apply_filters(df, filters)

    # Reuse latest ProfilingSnapshot for this version if no filters are active
    cached_profile = None
    if filters is None or _is_empty_filter(filters):
        snap = session.scalar(
            select(ProfilingSnapshot)
            .where(
                ProfilingSnapshot.dataset_id == dataset.id,
                ProfilingSnapshot.version_id == version.id,
            )
            .order_by(ProfilingSnapshot.created_at.desc())
        )
        if snap is not None:
            cached_profile = snap.profile_json

    started_at = datetime.now(timezone.utc)
    eda_result = compute_eda(filtered_df, cached_profile=cached_profile)
    kpi_result = calculate_kpis(filtered_df, mapping=mapping, custom_kpis=custom_kpis)

    groupby_rows: list[dict[str, Any]] = []
    if groupby_config and groupby_config.get("group_by") and groupby_config.get("metric"):
        groupby_rows = compute_groupby(
            filtered_df,
            list(groupby_config["group_by"]),
            str(groupby_config["metric"]),
            agg_func=str(groupby_config.get("agg_func", "sum")),
            sort_desc=bool(groupby_config.get("sort_desc", True)),
            limit=int(groupby_config.get("limit", 10)),
        )

    trend_rows: list[dict[str, Any]] = []
    if trend_config and trend_config.get("date_column"):
        trend_rows = compute_time_trend(
            filtered_df,
            str(trend_config["date_column"]),
            trend_config.get("metric_column"),
            agg_func=str(trend_config.get("agg_func", "sum")),
            freq=str(trend_config.get("freq", "ME")),
        )

    finished_at = datetime.now(timezone.utc)

    metrics_payload: dict[str, Any] = {
        "eda": eda_result,
        "kpis": kpi_result,
        "groupby": groupby_rows,
        "trend": trend_rows,
        "config": {
            "mapping": mapping.__dict__ if mapping else {},
            "filters": filters.__dict__ if filters else {},
            "groupby": groupby_config or {},
            "trend": trend_config or {},
        },
    }

    run = AnalyticsRun(
        dataset_id=dataset.id,
        version_id=version.id,
        pipeline_run_id=pipeline_run_id,
        created_by=actor.id,
        status=RunStatus.SUCCEEDED,
        started_at=started_at,
        finished_at=finished_at,
    )
    session.add(run)
    session.flush()

    for metric_key, metric_val in metrics_payload.items():
        session.add(AnalyticsResult(run_id=run.id, metric_key=metric_key, metric_json=metric_val))

    session.commit()
    session.refresh(run)

    logger.info(
        "dataset_analyzed dataset_id=%s version_id=%s run_id=%s rows=%s",
        dataset.id,
        version.id,
        run.id,
        len(filtered_df),
    )
    return AnalyticsRunDetail(
        summary=_to_summary(run, version.version_number),
        metrics=metrics_payload,
    )


def load_dataset_dataframe(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None = None,
    storage: DatasetStorage | None = None,
) -> tuple[Dataset, DatasetVersion, pd.DataFrame]:
    """Load an authorized dataset version DataFrame in read-only mode."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have access to it.")
    version = _resolve_version(session, dataset.id, version_id=version_id)
    df = _load_version_dataframe(dataset, version, storage=storage)
    return dataset, version, df


def execute_readonly_sql(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    raw_sql: str,
    *,
    version_id: uuid.UUID | None = None,
    params: dict[str, Any] | None = None,
    row_limit: int | None = None,
    timeout_ms: int | None = None,
    storage: DatasetStorage | None = None,
) -> SqlExecutionResult:
    """Execute an AST-validated SELECT query against a temp table of the authorized dataset."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    version = _resolve_version(session, dataset.id, version_id=version_id)
    df = _load_version_dataframe(dataset, version, storage=storage)

    settings = get_settings()
    effective_limit = min(int(row_limit or settings.sql_max_rows), settings.sql_max_rows)
    effective_timeout = max(1, int(timeout_ms or settings.sql_query_timeout_ms))
    bound_params = dict(params or {})

    validated = validate_readonly_sql(
        raw_sql,
        allowed_tables=("dataset",),
        allowed_columns=[str(c) for c in df.columns],
        max_rows=effective_limit,
        provided_params=bound_params,
    )

    sql_hash = hashlib.sha256(validated.normalized_sql.encode("utf-8")).hexdigest()[:16]
    t0 = time.perf_counter()

    # Execute inside an isolated temp table with Postgres READ ONLY transaction & statement_timeout
    bind = session.get_bind()
    with bind.connect() as conn:
        t1 = conn.begin()
        try:
            _materialize_temp_dataset_table(conn, df)
            t1.commit()
        except Exception:
            t1.rollback()
            raise

        t2 = conn.begin()
        try:
            conn.execute(text("SET LOCAL TRANSACTION READ ONLY"))
            conn.execute(text(f"SET LOCAL statement_timeout = {int(effective_timeout)}"))
            result = conn.execute(text(validated.normalized_sql), bound_params)
            col_names = tuple(result.keys())
            rows = [
                {col_names[idx]: _json_safe(val) for idx, val in enumerate(row)}
                for row in result.fetchall()
            ]
            t2.rollback()
        except DBAPIError as exc:
            t2.rollback()
            msg = str(exc.orig).lower() if exc.orig else str(exc).lower()
            if "statement timeout" in msg or "canceling statement" in msg:
                logger.warning(
                    "sql_query_timeout dataset_id=%s user_id=%s sql_hash=%s timeout_ms=%s",
                    dataset.id,
                    actor.id,
                    sql_hash,
                    effective_timeout,
                )
                raise AnalyticsError(
                    f"SQL query exceeded the {effective_timeout} ms execution timeout.",
                    "query_timeout",
                ) from exc
            logger.warning(
                "sql_query_failed dataset_id=%s user_id=%s sql_hash=%s error=%s",
                dataset.id,
                actor.id,
                sql_hash,
                type(exc).__name__,
            )
            raise AnalyticsError(f"Query execution error: {exc.orig}", "query_execution_error") from exc
        finally:
            t_cleanup = conn.begin()
            try:
                conn.execute(text("DROP TABLE IF EXISTS pg_temp.dataset"))
                t_cleanup.commit()
            except Exception:
                t_cleanup.rollback()

    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    logger.info(
        "sql_query_executed dataset_id=%s version_id=%s user_id=%s sql_hash=%s rows=%s duration_ms=%s",
        dataset.id,
        version.id,
        actor.id,
        sql_hash,
        len(rows),
        duration_ms,
    )
    return SqlExecutionResult(
        normalized_sql=validated.normalized_sql,
        applied_limit=validated.applied_limit,
        columns=col_names,
        rows=rows,
        row_count=len(rows),
        duration_ms=duration_ms,
    )


def list_analytics_runs(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    limit: int = 50,
) -> list[AnalyticsRunSummary]:
    """List persisted analytics runs for `dataset_id` newest first."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    clamped = max(1, min(limit, 200))
    rows = session.execute(
        select(AnalyticsRun, DatasetVersion.version_number)
        .join(DatasetVersion, DatasetVersion.id == AnalyticsRun.version_id)
        .where(AnalyticsRun.dataset_id == dataset_id)
        .order_by(AnalyticsRun.created_at.desc(), AnalyticsRun.id.desc())
        .limit(clamped)
    ).all()
    return [_to_summary(run, ver_num) for run, ver_num in rows]


def get_analytics_run(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    run_id: uuid.UUID,
) -> AnalyticsRunDetail:
    """Retrieve one persisted analytics run and its metrics."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    row = session.execute(
        select(AnalyticsRun, DatasetVersion.version_number)
        .join(DatasetVersion, DatasetVersion.id == AnalyticsRun.version_id)
        .where(AnalyticsRun.id == run_id, AnalyticsRun.dataset_id == dataset_id)
    ).one_or_none()
    if row is None:
        raise AnalyticsError("Analytics run was not found for this dataset.", "run_not_found")
    run, ver_num = row

    result_rows = session.scalars(
        select(AnalyticsResult).where(AnalyticsResult.run_id == run.id)
    ).all()
    metrics = {r.metric_key: r.metric_json for r in result_rows}
    return AnalyticsRunDetail(summary=_to_summary(run, ver_num), metrics=metrics)


def compare_analytics_runs(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    baseline_run_id: uuid.UUID,
    current_run_id: uuid.UUID,
) -> dict[str, Any]:
    """Compare KPIs between two persisted analytics runs."""
    base = get_analytics_run(session, actor, dataset_id, baseline_run_id)
    curr = get_analytics_run(session, actor, dataset_id, current_run_id)
    base_kpis = base.metrics.get("kpis", {}).get("kpis", {})
    curr_kpis = curr.metrics.get("kpis", {}).get("kpis", {})

    kpi_deltas: list[dict[str, Any]] = []
    for key in sorted(set(base_kpis) | set(curr_kpis)):
        b_val = (base_kpis.get(key) or {}).get("value")
        c_val = (curr_kpis.get(key) or {}).get("value")
        delta = None
        if isinstance(b_val, (int, float)) and isinstance(c_val, (int, float)):
            delta = round(float(c_val) - float(b_val), 4)
        kpi_deltas.append(
            {
                "kpi": (curr_kpis.get(key) or base_kpis.get(key) or {}).get("label", key),
                "before": b_val,
                "after": c_val,
                "delta": delta,
            }
        )
    return {
        "baseline_version": base.summary.version_number,
        "current_version": curr.summary.version_number,
        "kpi_deltas": kpi_deltas,
    }


def _materialize_temp_dataset_table(conn: Any, df: pd.DataFrame) -> None:
    if len(df.columns) == 0:
        raise AnalyticsError("Dataset has no columns to query.", "empty_dataset")

    col_defs: list[str] = []
    col_names: list[str] = []
    param_keys: list[str] = []
    for idx, raw_col in enumerate(df.columns):
        col = str(raw_col)
        col_names.append(col)
        quoted = '"' + col.replace('"', '""') + '"'
        series = df.iloc[:, idx]
        if pd.api.types.is_bool_dtype(series):
            pg_type = "BOOLEAN"
        elif pd.api.types.is_integer_dtype(series):
            pg_type = "BIGINT"
        elif pd.api.types.is_float_dtype(series):
            pg_type = "DOUBLE PRECISION"
        elif pd.api.types.is_datetime64_any_dtype(series):
            pg_type = "TIMESTAMPTZ"
        else:
            pg_type = "TEXT"
        col_defs.append(f"{quoted} {pg_type}")
        param_keys.append(f"c{idx}")

    conn.execute(text("DROP TABLE IF EXISTS pg_temp.dataset"))
    conn.execute(text(f"CREATE TEMP TABLE dataset ({', '.join(col_defs)}) ON COMMIT PRESERVE ROWS"))

    if len(df) == 0:
        return

    quoted_cols = ", ".join('"' + c.replace('"', '""') + '"' for c in col_names)
    placeholders = ", ".join(f":{k}" for k in param_keys)
    insert_sql = text(f"INSERT INTO pg_temp.dataset ({quoted_cols}) VALUES ({placeholders})")

    batch: list[dict[str, Any]] = []
    for row_tuple in df.itertuples(index=False, name=None):
        row_dict: dict[str, Any] = {}
        for idx, val in enumerate(row_tuple):
            if pd.isna(val):
                row_dict[f"c{idx}"] = None
            elif hasattr(val, "to_pydatetime"):
                row_dict[f"c{idx}"] = val.to_pydatetime()
            elif hasattr(val, "item"):
                row_dict[f"c{idx}"] = val.item()
            else:
                row_dict[f"c{idx}"] = val
        batch.append(row_dict)
        if len(batch) >= 500:
            conn.execute(insert_sql, batch)
            batch.clear()
    if batch:
        conn.execute(insert_sql, batch)


def _load_version_dataframe(
    dataset: Dataset,
    version: DatasetVersion,
    *,
    storage: DatasetStorage | None,
) -> pd.DataFrame:
    active_storage = _resolve_storage(dataset, storage)
    raw_bytes = active_storage.get_bytes(version.storage_key)
    cfg = version.config_json or {}
    df, _ = load_dataframe_from_bytes(
        dataset.file_format,
        raw_bytes,
        sheet_name=cfg.get("selected_sheet"),
        encoding=cfg.get("encoding"),
    )
    return df


def _resolve_version(
    session: Session,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None,
) -> DatasetVersion:
    if version_id is not None:
        version = session.scalar(
            select(DatasetVersion).where(
                DatasetVersion.id == version_id,
                DatasetVersion.dataset_id == dataset_id,
            )
        )
    else:
        version = session.scalar(
            select(DatasetVersion)
            .where(DatasetVersion.dataset_id == dataset_id)
            .order_by(DatasetVersion.version_number.desc())
        )
    if version is None:
        raise StorageError("Dataset version record was not found.", "version_not_found")
    return version


def _resolve_storage(dataset: Dataset, override: DatasetStorage | None) -> DatasetStorage:
    return resolve_storage_backend(dataset.storage_backend, override=override)


def _is_empty_filter(filters: FilterSpec) -> bool:
    return (
        not filters.date_column
        and not filters.numeric_ranges
        and not filters.categorical_filters
    )


def _json_safe(val: Any) -> Any:
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat()
    if hasattr(val, "item"):
        return val.item()
    return val


def _to_summary(run: AnalyticsRun, version_number: int) -> AnalyticsRunSummary:
    return AnalyticsRunSummary(
        id=run.id,
        dataset_id=run.dataset_id,
        version_id=run.version_id,
        version_number=version_number,
        pipeline_run_id=run.pipeline_run_id,
        status=run.status,
        started_at=run.started_at,
        finished_at=run.finished_at,
        created_at=run.created_at,
    )
