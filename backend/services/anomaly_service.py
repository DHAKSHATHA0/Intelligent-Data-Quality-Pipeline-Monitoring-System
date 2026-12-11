"""Application service for anomaly detection runs, persistence, review, and history."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.logging import redact_log_message
from backend.database.models import (
    Anomaly,
    AnomalyMethod,
    AnomalyRun,
    AnomalySeverity,
    Dataset,
    DatasetVersion,
    ProfilingSnapshot,
    RunStatus,
    StorageBackend,
)
from backend.ingestion.readers import load_dataframe_from_bytes
from backend.ingestion.storage import DatasetStorage, resolve_storage_backend
from backend.ml.anomaly_detector import AnomalyDetectionConfig, AnomalyDetector
from backend.profiling.profiler import DataProfiler
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset, user_can_write_dataset
from backend.services.errors import AnomalyError, IngestionError, PermissionDenied, StorageError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AnomalyInfo:
    id: uuid.UUID
    anomaly_run_id: uuid.UUID | None
    dataset_id: uuid.UUID
    version_id: uuid.UUID | None
    column_name: str | None
    method: AnomalyMethod
    observed_value: str | None
    expected_json: dict[str, Any]
    anomaly_score: float | None
    severity: AnomalySeverity
    explanation: str
    is_data_error: bool | None
    detected_at: datetime


@dataclass(frozen=True)
class AnomalyRunSummary:
    id: uuid.UUID
    dataset_id: uuid.UUID
    version_id: uuid.UUID | None
    version_number: int | None
    pipeline_run_id: uuid.UUID | None
    status: RunStatus
    anomaly_count: int
    config_json: dict[str, Any]
    summary_json: dict[str, Any]
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class AnomalyRunDetail:
    summary: AnomalyRunSummary
    anomalies: tuple[AnomalyInfo, ...]


def run_anomaly_detection(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    version_id: uuid.UUID | None = None,
    pipeline_run_id: uuid.UUID | None = None,
    config: AnomalyDetectionConfig | None = None,
    baseline_snapshot_id: uuid.UUID | None = None,
    storage: DatasetStorage | None = None,
) -> AnomalyRunDetail:
    """Run configured anomaly detectors on a dataset version and persist findings."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission to run anomaly detection.")

    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise PermissionDenied("Dataset not found or you do not have write permission to run anomaly detection.")

    version = _resolve_version(session, dataset.id, version_id=version_id)
    cfg = config or AnomalyDetectionConfig()
    cfg_dict = asdict(cfg)
    methods_list = _selected_methods(cfg)
    started_at = datetime.now(timezone.utc)

    try:
        active_storage = _resolve_storage(dataset, storage)
        raw_bytes = active_storage.get_bytes(version.storage_key)
        file_cfg = version.config_json or {}
        df, _ = load_dataframe_from_bytes(
            dataset.file_format,
            raw_bytes,
            sheet_name=file_cfg.get("selected_sheet"),
            encoding=file_cfg.get("encoding"),
        )

        curr_snap = session.scalar(
            select(ProfilingSnapshot)
            .where(ProfilingSnapshot.dataset_id == dataset.id, ProfilingSnapshot.version_id == version.id)
            .order_by(ProfilingSnapshot.created_at.desc())
        )
        current_profile = curr_snap.profile_json if curr_snap is not None else DataProfiler().profile_dataframe(df)

        baseline_profile: dict[str, Any] | None = None
        baseline_fp: str | None = None
        used_baseline_snapshot_id: str | None = None

        if cfg.enable_drift:
            if baseline_snapshot_id is not None:
                base_snap = session.scalar(
                    select(ProfilingSnapshot).where(
                        ProfilingSnapshot.id == baseline_snapshot_id,
                        ProfilingSnapshot.dataset_id == dataset.id,
                    )
                )
                if base_snap is None:
                    raise AnomalyError("Selected baseline profiling snapshot was not found.", "baseline_not_found")
            else:
                # Prefer latest snapshot from an earlier version, or older snapshot of same dataset
                base_snap = session.scalar(
                    select(ProfilingSnapshot)
                    .where(
                        ProfilingSnapshot.dataset_id == dataset.id,
                        ProfilingSnapshot.version_id != version.id,
                    )
                    .order_by(ProfilingSnapshot.created_at.desc())
                )
                if base_snap is None and curr_snap is not None:
                    base_snap = session.scalar(
                        select(ProfilingSnapshot)
                        .where(
                            ProfilingSnapshot.dataset_id == dataset.id,
                            ProfilingSnapshot.id != curr_snap.id,
                        )
                        .order_by(ProfilingSnapshot.created_at.desc())
                    )

            if base_snap is not None:
                baseline_profile = base_snap.profile_json
                baseline_fp = _profile_fingerprint(baseline_profile)
                used_baseline_snapshot_id = str(base_snap.id)

        current_fp = _profile_fingerprint(current_profile)
        report = AnomalyDetector().detect(
            df,
            cfg,
            baseline_profile=baseline_profile,
            current_profile=current_profile,
            baseline_fingerprint=baseline_fp,
            current_fingerprint=current_fp,
        )
    except (AnomalyError, StorageError, IngestionError) as exc:
        session.rollback()
        _persist_failed_anomaly_run(
            session,
            dataset_id=dataset.id,
            version_id=version.id,
            pipeline_run_id=pipeline_run_id,
            actor_id=actor.id,
            cfg_dict=cfg_dict,
            selected_methods=methods_list,
            error_code=getattr(exc, "code", "anomaly_error"),
            error_message=str(exc),
            started_at=started_at,
        )
        raise
    except Exception as exc:
        session.rollback()
        safe_msg = redact_log_message(str(exc)) or f"Anomaly detection failed ({type(exc).__name__})."
        _persist_failed_anomaly_run(
            session,
            dataset_id=dataset.id,
            version_id=version.id,
            pipeline_run_id=pipeline_run_id,
            actor_id=actor.id,
            cfg_dict=cfg_dict,
            selected_methods=methods_list,
            error_code="anomaly_execution_failed",
            error_message=safe_msg,
            started_at=started_at,
        )
        raise AnomalyError(safe_msg, "anomaly_execution_failed") from exc

    finished_at = datetime.now(timezone.utc)
    summary_payload = {
        **report.summary,
        "selected_methods": methods_list,
        "baseline_snapshot_id": used_baseline_snapshot_id,
        "drift_compared": baseline_profile is not None,
    }

    run = AnomalyRun(
        dataset_id=dataset.id,
        version_id=version.id,
        pipeline_run_id=pipeline_run_id,
        created_by=actor.id,
        status=RunStatus.SUCCEEDED,
        config_json=cfg_dict,
        summary_json=summary_payload,
        anomaly_count=len(report.findings),
        started_at=started_at,
        finished_at=finished_at,
    )
    session.add(run)
    session.flush()

    rows: list[Anomaly] = []
    for item in report.findings:
        expected_payload = {
            **item.expected_json,
            "anomaly_type": item.anomaly_type,
            "recommended_steps": item.recommended_steps,
        }
        if item.row_index is not None and "row_index" not in expected_payload:
            expected_payload["row_index"] = item.row_index

        row = Anomaly(
            anomaly_run_id=run.id,
            dataset_id=dataset.id,
            version_id=version.id,
            pipeline_run_id=pipeline_run_id,
            column_name=item.column_name,
            method=item.method,
            observed_value=item.observed_value,
            expected_json=expected_payload,
            anomaly_score=item.anomaly_score,
            severity=item.severity,
            explanation=item.explanation,
            is_data_error=None,
            detected_at=finished_at,
        )
        session.add(row)
        rows.append(row)

    session.commit()
    session.refresh(run)
    for row in rows:
        session.refresh(row)

    logger.info(
        "anomaly_detection_completed dataset_id=%s version_id=%s run_id=%s count=%s",
        dataset.id,
        version.id,
        run.id,
        len(rows),
    )
    return AnomalyRunDetail(
        summary=_to_run_summary(run, version.version_number),
        anomalies=tuple(_to_anomaly_info(r) for r in rows),
    )


def list_anomaly_runs(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    limit: int = 50,
) -> list[AnomalyRunSummary]:
    """List persisted anomaly runs for `dataset_id` newest first."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    clamped = max(1, min(limit, 200))
    rows = session.execute(
        select(AnomalyRun, DatasetVersion.version_number)
        .outerjoin(DatasetVersion, DatasetVersion.id == AnomalyRun.version_id)
        .where(AnomalyRun.dataset_id == dataset_id)
        .order_by(AnomalyRun.created_at.desc(), AnomalyRun.id.desc())
        .limit(clamped)
    ).all()
    return [_to_run_summary(run, vnum) for run, vnum in rows]


def get_anomaly_run(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    run_id: uuid.UUID,
) -> AnomalyRunDetail:
    """Retrieve one anomaly run and its findings (read permission required)."""
    if not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    row = session.execute(
        select(AnomalyRun, DatasetVersion.version_number)
        .outerjoin(DatasetVersion, DatasetVersion.id == AnomalyRun.version_id)
        .where(AnomalyRun.id == run_id, AnomalyRun.dataset_id == dataset_id)
    ).one_or_none()
    if row is None:
        raise AnomalyError("Anomaly detection run was not found for this dataset.", "run_not_found")
    run, vnum = row

    anomaly_rows = session.scalars(
        select(Anomaly)
        .where(Anomaly.anomaly_run_id == run.id)
        .order_by(Anomaly.created_at.asc(), Anomaly.id.asc())
    ).all()
    return AnomalyRunDetail(
        summary=_to_run_summary(run, vnum),
        anomalies=tuple(_to_anomaly_info(a) for a in anomaly_rows),
    )


def classify_anomaly(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    anomaly_id: uuid.UUID,
    *,
    is_data_error: bool | None,
) -> AnomalyInfo:
    """Record human review classification (`True`=error, `False`=valid outlier, `None`=unreviewed)."""
    if not user_can_write_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have write permission.")

    row = session.scalar(
        select(Anomaly).where(Anomaly.id == anomaly_id, Anomaly.dataset_id == dataset_id)
    )
    if row is None:
        raise AnomalyError("Anomaly record was not found for this dataset.", "anomaly_not_found")

    row.is_data_error = is_data_error
    session.commit()
    session.refresh(row)
    return _to_anomaly_info(row)


def compare_anomaly_runs(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    baseline_run_id: uuid.UUID,
    current_run_id: uuid.UUID,
) -> dict[str, Any]:
    """Compare two anomaly detection runs for severity and affected-column deltas."""
    base = get_anomaly_run(session, actor, dataset_id, baseline_run_id)
    curr = get_anomaly_run(session, actor, dataset_id, current_run_id)

    base_sev = base.summary.summary_json.get("severity_counts", {})
    curr_sev = curr.summary.summary_json.get("severity_counts", {})
    sev_deltas = {
        sev: int(curr_sev.get(sev, 0)) - int(base_sev.get(sev, 0))
        for sev in ("low", "medium", "high", "critical")
    }

    base_cols = {a.column_name or "<dataset>" for a in base.anomalies}
    curr_cols = {a.column_name or "<dataset>" for a in curr.anomalies}

    return {
        "count_before": base.summary.anomaly_count,
        "count_after": curr.summary.anomaly_count,
        "count_delta": curr.summary.anomaly_count - base.summary.anomaly_count,
        "severity_deltas": sev_deltas,
        "newly_affected_columns": sorted(curr_cols - base_cols),
        "resolved_columns": sorted(base_cols - curr_cols),
    }


def _selected_methods(cfg: AnomalyDetectionConfig) -> list[str]:
    mapping = (
        ("enable_zscore", "Z-score"),
        ("enable_modified_zscore", "Modified Z-score (MAD)"),
        ("enable_iqr", "IQR outliers"),
        ("enable_isolation_forest", "Isolation Forest (ML)"),
        ("enable_drift", "Volume & schema drift"),
        ("enable_time_series", "Time-series anomalies"),
    )
    return [label for attr, label in mapping if getattr(cfg, attr, False)]


def _persist_failed_anomaly_run(
    session: Session,
    *,
    dataset_id: uuid.UUID,
    version_id: uuid.UUID | None,
    pipeline_run_id: uuid.UUID | None,
    actor_id: uuid.UUID,
    cfg_dict: dict[str, Any],
    selected_methods: list[str],
    error_code: str,
    error_message: str,
    started_at: datetime,
) -> None:
    """Persist a sanitized failed `AnomalyRun` record so run history retains failures."""
    finished_at = datetime.now(timezone.utc)
    safe_msg = redact_log_message(error_message or "Anomaly detection failed.")[:500]
    failed_run = AnomalyRun(
        dataset_id=dataset_id,
        version_id=version_id,
        pipeline_run_id=pipeline_run_id,
        created_by=actor_id,
        status=RunStatus.FAILED,
        config_json=cfg_dict,
        summary_json={
            "selected_methods": selected_methods,
            "error_code": error_code,
            "error_message": safe_msg,
            "severity_counts": {"low": 0, "medium": 0, "high": 0, "critical": 0},
        },
        anomaly_count=0,
        started_at=started_at,
        finished_at=finished_at,
    )
    try:
        session.add(failed_run)
        session.commit()
    except Exception:
        session.rollback()
        logger.warning("anomaly_failed_run_persist_error dataset_id=%s", dataset_id)


def _profile_fingerprint(profile: dict[str, Any]) -> str:
    cols = [[c.get("name"), c.get("inferred_type")] for c in profile.get("columns", [])]
    return hashlib.sha256(json.dumps(cols, separators=(",", ":")).encode("utf-8")).hexdigest()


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


def _to_anomaly_info(row: Anomaly) -> AnomalyInfo:
    return AnomalyInfo(
        id=row.id,
        anomaly_run_id=row.anomaly_run_id,
        dataset_id=row.dataset_id,
        version_id=row.version_id,
        column_name=row.column_name,
        method=row.method,
        observed_value=row.observed_value,
        expected_json=dict(row.expected_json or {}),
        anomaly_score=float(row.anomaly_score) if row.anomaly_score is not None else None,
        severity=row.severity,
        explanation=row.explanation,
        is_data_error=row.is_data_error,
        detected_at=row.detected_at,
    )


def _to_run_summary(run: AnomalyRun, version_number: int | None) -> AnomalyRunSummary:
    return AnomalyRunSummary(
        id=run.id,
        dataset_id=run.dataset_id,
        version_id=run.version_id,
        version_number=version_number,
        pipeline_run_id=run.pipeline_run_id,
        status=run.status,
        anomaly_count=int(run.anomaly_count),
        config_json=dict(run.config_json or {}),
        summary_json=dict(run.summary_json or {}),
        started_at=run.started_at,
        finished_at=run.finished_at,
        created_at=run.created_at,
    )
