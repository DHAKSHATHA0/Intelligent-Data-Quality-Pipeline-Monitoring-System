"""Prometheus custom collector backed by read-only PostgreSQL queries and live health probes."""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from prometheus_client import CollectorRegistry, GCCollector, PlatformCollector, ProcessCollector
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, HistogramMetricFamily
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from backend.core.config import Settings, get_settings
from backend.database.models import (
    Anomaly,
    AnomalyMethod,
    AnomalyRun,
    AnomalySeverity,
    CleaningRun,
    Dataset,
    DatasetFormat,
    DatasetStatus,
    DatasetVersion,
    LoginAttempt,
    Pipeline,
    PipelineBusinessStatus,
    PipelineRun,
    PipelineTaskRun,
    RunStatus,
    TaskStatus,
    ValidationRun,
    VersionKind,
)
from backend.database.session import session_scope
from backend.pipelines.airflow_client import AirflowClient
from backend.pipelines.task_runner import PIPELINE_TASK_ORDER
from backend.services.health_service import database_status

logger = logging.getLogger(__name__)

_DURATION_BUCKETS: tuple[float, ...] = (1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0)
_QUALITY_SCORE_BUCKETS: tuple[float, ...] = (20.0, 40.0, 60.0, 70.0, 80.0, 90.0, 95.0, 100.0)

_COLLECTOR_SECTIONS: tuple[str, ...] = (
    "postgres_health",
    "pipelines",
    "datasets",
    "validation",
    "cleaning",
    "anomalies",
    "auth",
    "airflow_health",
    "storage",
)


class IdqMetricsCollector:
    """Custom Prometheus collector reading live operational telemetry without fabricating values."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
        airflow_client_factory: Callable[[], AirflowClient] | None = None,
        settings_provider: Callable[[], Settings] | None = None,
    ) -> None:
        self._session_factory = session_factory or session_scope
        self._airflow_client_factory = airflow_client_factory
        self._settings_provider = settings_provider or get_settings
        self._section_errors: dict[str, int] = {section: 0 for section in _COLLECTOR_SECTIONS}

    def describe(self) -> list[Any]:
        """Avoid calling live collect() at registration time; metric schemas stay dynamic."""
        return []

    def collect(self):  # type: ignore[no-untyped-def]
        start = time.perf_counter()
        settings = self._settings_provider()

        families: list[Any] = []
        families.extend(self._collect_db_sections())
        families.extend(self._collect_airflow_health(settings))
        families.extend(self._collect_storage(settings))

        duration = max(0.0, time.perf_counter() - start)
        scrape_duration = GaugeMetricFamily(
            "idq_exporter_scrape_duration_seconds",
            "Duration of one IDQ Prometheus metrics collection cycle in seconds.",
        )
        scrape_duration.add_metric([], duration)
        families.append(scrape_duration)

        errors_total = CounterMetricFamily(
            "idq_exporter_collection_errors_total",
            "Cumulative collector errors per subsystem section.",
            labels=["section"],
        )
        for section in _COLLECTOR_SECTIONS:
            errors_total.add_metric([section], float(self._section_errors[section]))
        families.append(errors_total)
        return families

    def _collect_db_sections(self) -> list[Any]:
        families: list[Any] = []
        try:
            with self._session_factory() as session:
                pg_up = self._run_db_section(
                    session,
                    "postgres_health",
                    lambda s: self._query_postgres_health(s),
                    fallback=None,
                )
                if pg_up is not None:
                    families.extend(pg_up)
                else:
                    families.extend(self._zero_postgres_health())

                pipelines_fam = self._run_db_section(
                    session, "pipelines", lambda s: self._query_pipelines(s), fallback=[]
                )
                families.extend(pipelines_fam)

                datasets_fam = self._run_db_section(
                    session, "datasets", lambda s: self._query_datasets(s), fallback=[]
                )
                families.extend(datasets_fam)

                validation_fam = self._run_db_section(
                    session, "validation", lambda s: self._query_validation(s), fallback=[]
                )
                families.extend(validation_fam)

                cleaning_fam = self._run_db_section(
                    session, "cleaning", lambda s: self._query_cleaning(s), fallback=[]
                )
                families.extend(cleaning_fam)

                anomalies_fam = self._run_db_section(
                    session, "anomalies", lambda s: self._query_anomalies(s), fallback=[]
                )
                families.extend(anomalies_fam)

                auth_fam = self._run_db_section(
                    session, "auth", lambda s: self._query_auth(s), fallback=[]
                )
                families.extend(auth_fam)
        except Exception as exc:
            self._section_errors["postgres_health"] += 1
            logger.warning("metrics_db_unavailable error_type=%s", type(exc).__name__)
            families.extend(self._zero_postgres_health())
        return families

    def _run_db_section(
        self,
        session: Session,
        section: str,
        fn: Callable[[Session], list[Any]],
        *,
        fallback: Any,
    ) -> Any:
        try:
            _ensure_read_only_tx(session)
            result = fn(session)
            session.rollback()
            return result
        except Exception as exc:
            self._section_errors[section] += 1
            logger.warning("metrics_section_failed section=%s error_type=%s", section, type(exc).__name__)
            try:
                session.rollback()
            except Exception:
                pass
            return fallback

    def _query_postgres_health(self, session: Session) -> list[Any]:
        status = database_status(session)
        pg_up = GaugeMetricFamily("idq_postgres_up", "Whether PostgreSQL is reachable and healthy (1=up, 0=down).")
        pg_up.add_metric([], 1.0 if status.connected else 0.0)

        pgvector_up = GaugeMetricFamily("idq_pgvector_up", "Whether the pgvector extension is installed (1=yes, 0=no).")
        pgvector_up.add_metric([], 1.0 if status.pgvector_version else 0.0)

        tables_present = GaugeMetricFamily(
            "idq_postgres_expected_tables_present",
            "Count of expected application tables currently present.",
        )
        tables_present.add_metric([], float(len(status.tables)))

        tables_missing = GaugeMetricFamily(
            "idq_postgres_expected_tables_missing",
            "Count of expected application tables missing from the schema.",
        )
        tables_missing.add_metric([], float(len(status.missing_tables)))
        return [pg_up, pgvector_up, tables_present, tables_missing]

    def _zero_postgres_health(self) -> list[Any]:
        pg_up = GaugeMetricFamily("idq_postgres_up", "Whether PostgreSQL is reachable and healthy (1=up, 0=down).")
        pg_up.add_metric([], 0.0)
        pgvector_up = GaugeMetricFamily("idq_pgvector_up", "Whether the pgvector extension is installed (1=yes, 0=no).")
        pgvector_up.add_metric([], 0.0)
        return [pg_up, pgvector_up]

    def _query_pipelines(self, session: Session) -> list[Any]:
        active_count = session.scalar(
            select(func.count()).select_from(Pipeline).where(Pipeline.is_active.is_(True), Pipeline.is_paused.is_(False))
        ) or 0
        paused_count = session.scalar(
            select(func.count()).select_from(Pipeline).where(Pipeline.is_active.is_(True), Pipeline.is_paused.is_(True))
        ) or 0
        disabled_count = session.scalar(
            select(func.count()).select_from(Pipeline).where(Pipeline.is_active.is_(False))
        ) or 0

        pipelines_gauge = GaugeMetricFamily(
            "idq_pipelines_configured",
            "Number of configured pipelines by state.",
            labels=["state"],
        )
        pipelines_gauge.add_metric(["active"], float(active_count))
        pipelines_gauge.add_metric(["paused"], float(paused_count))
        pipelines_gauge.add_metric(["disabled"], float(disabled_count))

        run_rows = session.execute(
            select(PipelineRun.business_status, func.count()).group_by(PipelineRun.business_status)
        ).all()
        run_map = {status: int(cnt) for status, cnt in run_rows}
        runs_total = CounterMetricFamily(
            "idq_pipeline_runs_total",
            "Total persisted pipeline runs by business status.",
            labels=["status"],
        )
        for st in PipelineBusinessStatus:
            runs_total.add_metric([st.value], float(run_map.get(st, 0)))

        in_progress = GaugeMetricFamily(
            "idq_pipeline_runs_in_progress",
            "Number of pipeline runs currently queued or running.",
        )
        in_progress.add_metric(
            [],
            float(run_map.get(PipelineBusinessStatus.QUEUED, 0) + run_map.get(PipelineBusinessStatus.RUNNING, 0)),
        )

        last_success_dt = session.scalar(
            select(func.max(PipelineRun.finished_at)).where(
                PipelineRun.business_status == PipelineBusinessStatus.SUCCEEDED
            )
        )
        last_success = GaugeMetricFamily(
            "idq_pipeline_last_success_timestamp_seconds",
            "Unix timestamp of the most recent succeeded pipeline run (0 if none).",
        )
        last_success.add_metric([], last_success_dt.timestamp() if last_success_dt is not None else 0.0)

        duration_rows = session.execute(
            select(PipelineRun.business_status, PipelineRun.started_at, PipelineRun.finished_at).where(
                PipelineRun.started_at.is_not(None),
                PipelineRun.finished_at.is_not(None),
            )
        ).all()
        duration_hist = HistogramMetricFamily(
            "idq_pipeline_run_duration_seconds",
            "Observed pipeline execution durations from started_at to finished_at.",
            labels=["status"],
        )
        for st in (
            PipelineBusinessStatus.SUCCEEDED,
            PipelineBusinessStatus.FAILED,
            PipelineBusinessStatus.PARTIAL,
        ):
            durations = [
                max(0.0, (finished - started).total_seconds())
                for row_st, started, finished in duration_rows
                if row_st == st
            ]
            buckets, total_sum = _build_histogram_buckets(durations, _DURATION_BUCKETS)
            duration_hist.add_metric([st.value], buckets=buckets, sum_value=total_sum)

        task_rows = session.execute(
            select(PipelineTaskRun.task_id, PipelineTaskRun.status, func.count()).group_by(
                PipelineTaskRun.task_id, PipelineTaskRun.status
            )
        ).all()
        task_map = {(tid, tst): int(cnt) for tid, tst, cnt in task_rows}
        task_total = CounterMetricFamily(
            "idq_pipeline_task_runs_total",
            "Total persisted pipeline task attempts by DAG task_id and status.",
            labels=["task_id", "status"],
        )
        seen_task_ids = set(PIPELINE_TASK_ORDER) | {tid for tid, _ in task_map}
        for tid in sorted(seen_task_ids):
            for tst in TaskStatus:
                cnt = task_map.get((tid, tst), 0)
                if tid in PIPELINE_TASK_ORDER or cnt > 0:
                    task_total.add_metric([tid, tst.value], float(cnt))

        retry_rows = session.execute(
            select(PipelineTaskRun.task_id, func.count())
            .where((PipelineTaskRun.try_number > 1) | (PipelineTaskRun.status == TaskStatus.UP_FOR_RETRY))
            .group_by(PipelineTaskRun.task_id)
        ).all()
        retry_map = {tid: int(cnt) for tid, cnt in retry_rows}
        retries_total = CounterMetricFamily(
            "idq_pipeline_task_retries_total",
            "Total pipeline task retry attempts by DAG task_id.",
            labels=["task_id"],
        )
        for tid in PIPELINE_TASK_ORDER:
            retries_total.add_metric([tid], float(retry_map.get(tid, 0)))

        return [
            pipelines_gauge,
            runs_total,
            in_progress,
            last_success,
            duration_hist,
            task_total,
            retries_total,
        ]

    def _query_datasets(self, session: Session) -> list[Any]:
        ds_rows = session.execute(
            select(Dataset.file_format, Dataset.status, func.count()).group_by(Dataset.file_format, Dataset.status)
        ).all()
        ds_map = {(fmt, st): int(cnt) for fmt, st, cnt in ds_rows}
        ds_gauge = GaugeMetricFamily(
            "idq_datasets_total",
            "Registered datasets grouped by file format and lifecycle status.",
            labels=["file_format", "status"],
        )
        for fmt in DatasetFormat:
            for st in DatasetStatus:
                ds_gauge.add_metric([fmt.value, st.value], float(ds_map.get((fmt, st), 0)))

        total_bytes = session.scalar(select(func.coalesce(func.sum(Dataset.file_size_bytes), 0))) or 0
        bytes_gauge = GaugeMetricFamily(
            "idq_dataset_bytes_total",
            "Total registered raw dataset bytes across all datasets.",
        )
        bytes_gauge.add_metric([], float(total_bytes))

        ver_rows = session.execute(
            select(DatasetVersion.kind, func.count()).group_by(DatasetVersion.kind)
        ).all()
        ver_map = {kind: int(cnt) for kind, cnt in ver_rows}
        ver_gauge = GaugeMetricFamily(
            "idq_dataset_versions_total",
            "Persisted dataset versions by kind (original or cleaned).",
            labels=["kind"],
        )
        for kind in VersionKind:
            ver_gauge.add_metric([kind.value], float(ver_map.get(kind, 0)))

        return [ds_gauge, bytes_gauge, ver_gauge]

    def _query_validation(self, session: Session) -> list[Any]:
        val_rows = session.execute(
            select(ValidationRun.status, func.count()).group_by(ValidationRun.status)
        ).all()
        val_map = {st: int(cnt) for st, cnt in val_rows}
        val_runs = CounterMetricFamily(
            "idq_validation_runs_total",
            "Total data quality validation runs by status.",
            labels=["status"],
        )
        for st in RunStatus:
            val_runs.add_metric([st.value], float(val_map.get(st, 0)))

        critical_count = session.scalar(
            select(func.count()).select_from(ValidationRun).where(ValidationRun.has_critical_failure.is_(True))
        ) or 0
        critical_counter = CounterMetricFamily(
            "idq_validation_critical_failures_total",
            "Total validation runs containing one or more critical quality failures.",
        )
        critical_counter.add_metric([], float(critical_count))

        sums = session.execute(
            select(
                func.coalesce(func.sum(ValidationRun.passed_count), 0),
                func.coalesce(func.sum(ValidationRun.failed_count), 0),
                func.coalesce(func.sum(ValidationRun.warning_count), 0),
                func.coalesce(func.sum(ValidationRun.skipped_count), 0),
                func.coalesce(func.sum(ValidationRun.unavailable_count), 0),
            )
        ).one()
        checks_counter = CounterMetricFamily(
            "idq_validation_checks_total",
            "Cumulative quality check counts across validation runs by outcome.",
            labels=["outcome"],
        )
        for outcome, val in zip(("passed", "failed", "warning", "skipped", "unavailable"), sums):
            checks_counter.add_metric([outcome], float(val or 0))

        # Latest non-null quality score per dataset (keeps label cardinality zero)
        scored_rows = session.execute(
            select(ValidationRun.dataset_id, ValidationRun.quality_score)
            .where(ValidationRun.quality_score.is_not(None))
            .order_by(ValidationRun.dataset_id, ValidationRun.created_at.desc())
        ).all()
        latest_by_dataset: dict[Any, float] = {}
        for ds_id, score in scored_rows:
            if ds_id not in latest_by_dataset and score is not None:
                latest_by_dataset[ds_id] = float(score)

        scores = list(latest_by_dataset.values())
        avg_score = GaugeMetricFamily(
            "idq_validation_quality_score_avg",
            "Average latest data quality score across scored datasets (0 when none scored).",
        )
        avg_score.add_metric([], (sum(scores) / len(scores)) if scores else 0.0)

        min_score = GaugeMetricFamily(
            "idq_validation_quality_score_min",
            "Minimum latest data quality score across scored datasets (0 when none scored).",
        )
        min_score.add_metric([], min(scores) if scores else 0.0)

        scored_datasets = GaugeMetricFamily(
            "idq_validation_scored_datasets",
            "Number of datasets with at least one scored validation run.",
        )
        scored_datasets.add_metric([], float(len(scores)))

        score_hist = HistogramMetricFamily(
            "idq_validation_quality_score_distribution",
            "Distribution of latest data quality scores across scored datasets.",
        )
        buckets, sum_val = _build_histogram_buckets(scores, _QUALITY_SCORE_BUCKETS)
        score_hist.add_metric([], buckets=buckets, sum_value=sum_val)

        return [
            val_runs,
            critical_counter,
            checks_counter,
            avg_score,
            min_score,
            scored_datasets,
            score_hist,
        ]

    def _query_cleaning(self, session: Session) -> list[Any]:
        clean_rows = session.execute(
            select(CleaningRun.status, func.count()).group_by(CleaningRun.status)
        ).all()
        clean_map = {st: int(cnt) for st, cnt in clean_rows}
        runs_counter = CounterMetricFamily(
            "idq_cleaning_runs_total",
            "Total data cleaning runs by status.",
            labels=["status"],
        )
        for st in RunStatus:
            runs_counter.add_metric([st.value], float(clean_map.get(st, 0)))

        modified_sum, removed_sum = session.execute(
            select(
                func.coalesce(func.sum(CleaningRun.rows_modified), 0),
                func.coalesce(func.sum(CleaningRun.rows_removed), 0),
            )
        ).one()
        mod_counter = CounterMetricFamily(
            "idq_cleaning_rows_modified_total",
            "Cumulative rows modified across persisted cleaning runs.",
        )
        mod_counter.add_metric([], float(modified_sum or 0))

        rem_counter = CounterMetricFamily(
            "idq_cleaning_rows_removed_total",
            "Cumulative rows removed across persisted cleaning runs.",
        )
        rem_counter.add_metric([], float(removed_sum or 0))

        return [runs_counter, mod_counter, rem_counter]

    def _query_anomalies(self, session: Session) -> list[Any]:
        run_rows = session.execute(
            select(AnomalyRun.status, func.count()).group_by(AnomalyRun.status)
        ).all()
        run_map = {st: int(cnt) for st, cnt in run_rows}
        runs_counter = CounterMetricFamily(
            "idq_anomaly_runs_total",
            "Total anomaly detection runs by status.",
            labels=["status"],
        )
        for st in RunStatus:
            runs_counter.add_metric([st.value], float(run_map.get(st, 0)))

        anom_rows = session.execute(
            select(Anomaly.severity, Anomaly.method, func.count()).group_by(Anomaly.severity, Anomaly.method)
        ).all()
        anom_map = {(sev, meth): int(cnt) for sev, meth, cnt in anom_rows}
        anom_counter = CounterMetricFamily(
            "idq_anomalies_detected_total",
            "Total detected anomalies grouped by severity and method.",
            labels=["severity", "method"],
        )
        for sev in AnomalySeverity:
            for meth in AnomalyMethod:
                cnt = anom_map.get((sev, meth), 0)
                anom_counter.add_metric([sev.value, meth.value], float(cnt))

        return [runs_counter, anom_counter]

    def _query_auth(self, session: Session) -> list[Any]:
        attempt_rows = session.execute(
            select(LoginAttempt.succeeded, func.count()).group_by(LoginAttempt.succeeded)
        ).all()
        attempt_map = {bool(ok): int(cnt) for ok, cnt in attempt_rows}
        attempts_counter = CounterMetricFamily(
            "idq_auth_login_attempts_total",
            "Total authentication login attempts by outcome.",
            labels=["outcome"],
        )
        attempts_counter.add_metric(["succeeded"], float(attempt_map.get(True, 0)))
        attempts_counter.add_metric(["failed"], float(attempt_map.get(False, 0)))
        return [attempts_counter]

    def _collect_airflow_health(self, settings: Settings) -> list[Any]:
        available = 0.0
        sched_up = 0.0
        meta_up = 0.0
        try:
            client = self._airflow_client_factory() if self._airflow_client_factory else AirflowClient(settings)
            health = client.health()
            available = 1.0 if health.available else 0.0
            sched_up = 1.0 if health.scheduler_status == "healthy" else 0.0
            meta_up = 1.0 if health.metadatabase_status == "healthy" else 0.0
        except Exception as exc:
            self._section_errors["airflow_health"] += 1
            logger.warning("metrics_airflow_probe_failed error_type=%s", type(exc).__name__)

        g_avail = GaugeMetricFamily("idq_airflow_up", "Whether Apache Airflow API is reachable (1=up, 0=down).")
        g_avail.add_metric([], available)
        g_sched = GaugeMetricFamily(
            "idq_airflow_scheduler_up",
            "Whether Apache Airflow scheduler heartbeat is healthy (1=healthy, 0=unhealthy).",
        )
        g_sched.add_metric([], sched_up)
        g_meta = GaugeMetricFamily(
            "idq_airflow_metadatabase_up",
            "Whether Apache Airflow metadata database is healthy (1=healthy, 0=unhealthy).",
        )
        g_meta.add_metric([], meta_up)
        return [g_avail, g_sched, g_meta]

    def _collect_storage(self, settings: Settings) -> list[Any]:
        free_b = 0.0
        total_b = 0.0
        used_b = 0.0
        backend = settings.storage_backend

        g_backend = GaugeMetricFamily(
            "idq_storage_backend_info",
            "Active dataset storage backend configuration (1=configured).",
            labels=["backend"],
        )
        g_backend.add_metric([backend], 1.0)

        if backend == "local":
            try:
                target = Path(settings.storage_local_path)
                target.mkdir(parents=True, exist_ok=True)
                usage = shutil.disk_usage(target)
                free_b = float(usage.free)
                total_b = float(usage.total)
                used_b = float(usage.used)
            except Exception as exc:
                self._section_errors["storage"] += 1
                logger.warning("metrics_storage_probe_failed error_type=%s", type(exc).__name__)
        else:
            # S3 object storage has unbounded capacity; still expose zero local disk gauges
            # without raising storage scrape errors if local mount is absent.
            try:
                target = Path(settings.storage_local_path)
                if target.exists():
                    usage = shutil.disk_usage(target)
                    free_b = float(usage.free)
                    total_b = float(usage.total)
                    used_b = float(usage.used)
            except OSError:
                pass

        g_free = GaugeMetricFamily("idq_storage_free_bytes", "Free disk space in bytes on dataset storage path.")
        g_free.add_metric([], free_b)
        g_total = GaugeMetricFamily("idq_storage_total_bytes", "Total disk capacity in bytes on dataset storage path.")
        g_total.add_metric([], total_b)
        g_used = GaugeMetricFamily("idq_storage_used_bytes", "Used disk space in bytes on dataset storage path.")
        g_used.add_metric([], used_b)
        return [g_backend, g_free, g_total, g_used]


def _ensure_read_only_tx(session: Session) -> None:
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        session.execute(text("SET TRANSACTION READ ONLY"))


def _build_histogram_buckets(
    values: list[float],
    bounds: tuple[float, ...],
) -> tuple[list[tuple[str, float]], float]:
    buckets: list[tuple[str, float]] = []
    for bound in bounds:
        count = sum(1 for v in values if v <= bound)
        buckets.append((str(bound), float(count)))
    buckets.append(("+Inf", float(len(values))))
    return buckets, float(sum(values))


def build_metrics_registry(
    *,
    collector: IdqMetricsCollector | None = None,
    include_runtime_collectors: bool = True,
) -> CollectorRegistry:
    """Create a dedicated CollectorRegistry for the IDQ exporter."""
    registry = CollectorRegistry(auto_describe=True)
    if include_runtime_collectors:
        GCCollector(registry=registry)
        PlatformCollector(registry=registry)
        try:
            ProcessCollector(registry=registry)
        except Exception:
            # ProcessCollector relies on /proc on Linux; skip cleanly if unsupported on host OS
            pass
    registry.register(collector or IdqMetricsCollector())
    return registry
