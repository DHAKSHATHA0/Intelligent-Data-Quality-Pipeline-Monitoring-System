"""Authorized, bounded, read-only evidence collection from persisted IDQ services and models."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.database.models import CheckStatus
from backend.services.analytics_service import get_analytics_run, list_analytics_runs
from backend.services.anomaly_service import get_anomaly_run, list_anomaly_runs
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset
from backend.services.cleaning_service import get_cleaning_run, list_cleaning_runs
from backend.services.dataset_service import get_dataset, list_datasets
from backend.services.errors import PermissionDenied
from backend.services.pipeline_service import get_pipeline_run, list_pipeline_runs
from backend.services.profiling_service import get_profiling_snapshot, list_profiling_snapshots
from backend.services.quality_service import get_validation_run, list_validation_runs

MAX_TEXT_FIELD = 300


@dataclass(frozen=True)
class EvidenceItem:
    source_type: str
    source_id: str
    dataset_id: str | None
    dataset_name: str | None
    timestamp: str | None
    title: str
    facts: dict[str, Any] = field(default_factory=dict)

    def to_citation_dict(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type,
            "source_id": self.source_id,
            "dataset_id": self.dataset_id,
            "dataset_name": self.dataset_name,
            "timestamp": self.timestamp,
            "title": self.title,
            "facts": self.facts,
        }


@dataclass(frozen=True)
class EvidenceBundle:
    dataset_id: uuid.UUID | None
    dataset_name: str | None
    items: tuple[EvidenceItem, ...]
    missing_areas: tuple[str, ...]

    def to_prompt_payload(self) -> list[dict[str, Any]]:
        return [item.to_citation_dict() for item in self.items]


def collect_evidence(
    session: Session,
    actor: AuthenticatedUser,
    *,
    dataset_id: uuid.UUID | None = None,
    max_datasets: int = 5,
    max_runs_per_area: int = 2,
    max_items: int = 30,
) -> EvidenceBundle:
    """Collect bounded, authorized IDQ telemetry from existing domain services (never raw datasets)."""
    if not actor.is_active:
        raise PermissionDenied("Active account is required to access IDQ evidence.")

    if dataset_id is not None:
        if not user_can_read_dataset(session, actor, dataset_id):
            raise PermissionDenied("Dataset not found or you do not have access to it.")
        return _collect_for_dataset(
            session,
            actor,
            dataset_id=dataset_id,
            max_runs=max(1, min(max_runs_per_area, 5)),
            max_items=max(1, min(max_items, 50)),
        )

    return _collect_platform_overview(
        session,
        actor,
        max_datasets=max(1, min(max_datasets, 10)),
        max_items=max(1, min(max_items, 50)),
    )


def _collect_for_dataset(
    session: Session,
    actor: AuthenticatedUser,
    *,
    dataset_id: uuid.UUID,
    max_runs: int,
    max_items: int,
) -> EvidenceBundle:
    items: list[EvidenceItem] = []
    missing: list[str] = []

    ds_detail = get_dataset(session, actor, dataset_id)
    ds_summary = ds_detail.summary
    ds_name = _trunc(ds_summary.name, 120)

    items.append(
        EvidenceItem(
            source_type="dataset",
            source_id=str(ds_summary.id),
            dataset_id=str(ds_summary.id),
            dataset_name=ds_name,
            timestamp=_iso(ds_summary.created_at),
            title=f"Dataset '{ds_name}' ({ds_summary.file_format.value})",
            facts={
                "status": ds_summary.status.value,
                "file_format": ds_summary.file_format.value,
                "file_size_bytes": ds_summary.file_size_bytes,
                "version_count": len(ds_detail.versions),
                "versions": [
                    {
                        "version_number": v.version_number,
                        "kind": v.kind.value,
                        "row_count": v.row_count,
                        "column_count": v.column_count,
                    }
                    for v in ds_detail.versions[-5:]
                ],
                "columns": [
                    {"name": _trunc(c.name, 80), "inferred_type": c.inferred_type}
                    for c in ds_detail.columns[:25]
                ],
                "column_list_truncated": len(ds_detail.columns) > 25,
            },
        )
    )

    # Profiling snapshots
    prof_snaps = list_profiling_snapshots(session, actor, dataset_id, limit=max_runs)
    if not prof_snaps:
        missing.append("profiling_snapshots")
    else:
        for snap_sum in prof_snaps[:max_runs]:
            snap_detail = get_profiling_snapshot(session, actor, dataset_id, snap_sum.id)
            cols = snap_detail.profile_json.get("columns", [])
            top_missing = sorted(
                (
                    {"column": _trunc(str(c.get("name", "")), 80), "missing_pct": c.get("missing_pct", 0.0)}
                    for c in cols
                    if float(c.get("missing_pct") or 0.0) > 0
                ),
                key=lambda item: float(item["missing_pct"]),
                reverse=True,
            )[:8]
            items.append(
                EvidenceItem(
                    source_type="profiling_snapshot",
                    source_id=str(snap_sum.id),
                    dataset_id=str(dataset_id),
                    dataset_name=ds_name,
                    timestamp=_iso(snap_sum.created_at),
                    title=f"Profiling snapshot v{snap_sum.version_number}",
                    facts={
                        "version_number": snap_sum.version_number,
                        "row_count": snap_sum.row_count,
                        "column_count": snap_sum.column_count,
                        "duplicate_row_count": snap_sum.duplicate_row_count,
                        "total_missing_pct": snap_sum.total_missing_pct,
                        "columns_with_missing": top_missing,
                    },
                )
            )

    # Validation runs and failed rules
    val_runs = list_validation_runs(session, actor, dataset_id, limit=max_runs)
    if not val_runs:
        missing.append("validation_runs")
    else:
        for vsum in val_runs[:max_runs]:
            vdetail = get_validation_run(session, actor, dataset_id, vsum.id)
            failed_rules = [
                {
                    "rule_name": _trunc(r.rule_name, 100),
                    "dimension": r.dimension.value,
                    "severity": r.severity.value,
                    "status": r.status.value,
                    "failed_row_count": r.failed_row_count,
                    "message": _trunc(str((r.details_json or {}).get("message", "")), 180),
                }
                for r in vdetail.results
                if r.status in {CheckStatus.FAILED, CheckStatus.WARNING}
            ][:10]
            items.append(
                EvidenceItem(
                    source_type="validation_run",
                    source_id=str(vsum.id),
                    dataset_id=str(dataset_id),
                    dataset_name=ds_name,
                    timestamp=_iso(vsum.created_at),
                    title=f"Data quality validation v{vsum.version_number}",
                    facts={
                        "version_number": vsum.version_number,
                        "status": vsum.status.value,
                        "quality_score": vsum.quality_score,
                        "has_critical_failure": vsum.has_critical_failure,
                        "passed_count": vsum.passed_count,
                        "failed_count": vsum.failed_count,
                        "warning_count": vsum.warning_count,
                        "failed_or_warning_rules": failed_rules,
                    },
                )
            )

    # Cleaning operations and results
    clean_runs = list_cleaning_runs(session, actor, dataset_id, limit=max_runs)
    if not clean_runs:
        missing.append("cleaning_runs")
    else:
        for csum in clean_runs[:max_runs]:
            cdetail = get_cleaning_run(session, actor, dataset_id, csum.id)
            items.append(
                EvidenceItem(
                    source_type="cleaning_run",
                    source_id=str(csum.id),
                    dataset_id=str(dataset_id),
                    dataset_name=ds_name,
                    timestamp=_iso(csum.created_at),
                    title=f"Cleaning run ({csum.status.value})",
                    facts={
                        "status": csum.status.value,
                        "approved": csum.approved,
                        "source_version_number": csum.source_version_number,
                        "output_version_number": csum.output_version_number,
                        "rows_in": csum.rows_in,
                        "rows_out": csum.rows_out,
                        "rows_modified": csum.rows_modified,
                        "rows_removed": csum.rows_removed,
                        "operations": [
                            {
                                "sequence": op.sequence,
                                "operation_type": op.operation_type,
                                "rows_affected": op.rows_affected,
                                "status": op.status.value,
                            }
                            for op in cdetail.operations[:10]
                        ],
                    },
                )
            )

    # Analytics results
    ana_runs = list_analytics_runs(session, actor, dataset_id, limit=max_runs)
    if not ana_runs:
        missing.append("analytics_runs")
    else:
        for asum in ana_runs[:max_runs]:
            adetail = get_analytics_run(session, actor, dataset_id, asum.id)
            kpis = adetail.metrics.get("kpis") or {}
            kpi_summary = kpis.get("kpis") if isinstance(kpis, dict) else kpis
            eda = adetail.metrics.get("eda") or {}
            items.append(
                EvidenceItem(
                    source_type="analytics_run",
                    source_id=str(asum.id),
                    dataset_id=str(dataset_id),
                    dataset_name=ds_name,
                    timestamp=_iso(asum.created_at),
                    title=f"Analytics run v{asum.version_number}",
                    facts={
                        "version_number": asum.version_number,
                        "status": asum.status.value,
                        "eda_overview": eda.get("overview") if isinstance(eda, dict) else {},
                        "kpis": _bounded_kpis(kpi_summary),
                    },
                )
            )

    # Anomaly detection results
    anom_runs = list_anomaly_runs(session, actor, dataset_id, limit=max_runs)
    if not anom_runs:
        missing.append("anomaly_runs")
    else:
        for an_sum in anom_runs[:max_runs]:
            an_detail = get_anomaly_run(session, actor, dataset_id, an_sum.id)
            items.append(
                EvidenceItem(
                    source_type="anomaly_run",
                    source_id=str(an_sum.id),
                    dataset_id=str(dataset_id),
                    dataset_name=ds_name,
                    timestamp=_iso(an_sum.created_at),
                    title=f"Anomaly detection run ({an_sum.anomaly_count} findings)",
                    facts={
                        "version_number": an_sum.version_number,
                        "status": an_sum.status.value,
                        "anomaly_count": an_sum.anomaly_count,
                        "severity_counts": (an_sum.summary_json or {}).get("severity_counts", {}),
                        "top_anomalies": [
                            {
                                "id": str(a.id),
                                "column_name": _trunc(str(a.column_name or "<dataset>"), 80),
                                "method": a.method.value,
                                "severity": a.severity.value,
                                "observed_value": _trunc(str(a.observed_value or ""), 80),
                                "explanation": _trunc(a.explanation, 180),
                                "is_data_error": a.is_data_error,
                            }
                            for a in an_detail.anomalies[:10]
                        ],
                    },
                )
            )

    # Pipeline runs, tasks, and logs
    pipe_runs = list_pipeline_runs(session, actor, dataset_id=dataset_id, limit=max_runs)
    if not pipe_runs:
        missing.append("pipeline_runs")
    else:
        for prun in pipe_runs[:max_runs]:
            pdetail = get_pipeline_run(session, actor, prun.id)
            items.append(_pipeline_evidence_item(pdetail, ds_name=ds_name))

    return EvidenceBundle(
        dataset_id=dataset_id,
        dataset_name=ds_name,
        items=tuple(items[:max_items]),
        missing_areas=tuple(missing),
    )


def _collect_platform_overview(
    session: Session,
    actor: AuthenticatedUser,
    *,
    max_datasets: int,
    max_items: int,
) -> EvidenceBundle:
    items: list[EvidenceItem] = []
    missing: list[str] = []

    datasets, total_datasets = list_datasets(session, actor, limit=max_datasets, offset=0)
    ds_name_map = {ds.id: _trunc(ds.name, 120) for ds in datasets}

    if total_datasets == 0:
        missing.append("datasets")
    else:
        for ds in datasets:
            latest_val = list_validation_runs(session, actor, ds.id, limit=1)
            latest_anom = list_anomaly_runs(session, actor, ds.id, limit=1)
            latest_prof = list_profiling_snapshots(session, actor, ds.id, limit=1)
            items.append(
                EvidenceItem(
                    source_type="dataset",
                    source_id=str(ds.id),
                    dataset_id=str(ds.id),
                    dataset_name=_trunc(ds.name, 120),
                    timestamp=_iso(ds.created_at),
                    title=f"Accessible dataset '{_trunc(ds.name, 120)}'",
                    facts={
                        "total_accessible_datasets": total_datasets,
                        "status": ds.status.value,
                        "file_format": ds.file_format.value,
                        "row_count": ds.row_count,
                        "column_count": ds.column_count,
                        "latest_quality_score": latest_val[0].quality_score if latest_val else None,
                        "latest_has_critical_failure": latest_val[0].has_critical_failure if latest_val else None,
                        "latest_anomaly_count": latest_anom[0].anomaly_count if latest_anom else None,
                        "latest_duplicate_rows": latest_prof[0].duplicate_row_count if latest_prof else None,
                    },
                )
            )

    pipe_runs = list_pipeline_runs(session, actor, limit=5)
    if not pipe_runs:
        missing.append("pipeline_runs")
    else:
        for prun in pipe_runs[:5]:
            pdetail = get_pipeline_run(session, actor, prun.id)
            items.append(_pipeline_evidence_item(pdetail, ds_name=ds_name_map.get(prun.dataset_id)))

    return EvidenceBundle(
        dataset_id=None,
        dataset_name=None,
        items=tuple(items[:max_items]),
        missing_areas=tuple(missing),
    )


def _pipeline_evidence_item(pdetail: Any, *, ds_name: str | None) -> EvidenceItem:
    summary = pdetail.summary
    return EvidenceItem(
        source_type="pipeline_run",
        source_id=str(summary.id),
        dataset_id=str(summary.dataset_id),
        dataset_name=ds_name,
        timestamp=_iso(summary.finished_at or summary.started_at or summary.created_at),
        title=f"Pipeline '{_trunc(summary.pipeline_name, 100)}' ({summary.business_status.value})",
        facts={
            "pipeline_id": str(summary.pipeline_id),
            "pipeline_name": _trunc(summary.pipeline_name, 100),
            "airflow_dag_id": summary.airflow_dag_id,
            "airflow_dag_run_id": summary.airflow_dag_run_id,
            "business_status": summary.business_status.value,
            "duration_seconds": summary.duration_seconds,
            "error_message": _trunc(str(summary.error_message or ""), 220) if summary.error_message else None,
            "tasks": [
                {
                    "task_id": t.task_id,
                    "status": t.status.value,
                    "try_number": t.try_number,
                    "duration_seconds": t.duration_seconds,
                    "error_message": _trunc(str(t.error_message), 160) if t.error_message else None,
                }
                for t in pdetail.tasks[:12]
            ],
            "recent_logs": [
                {
                    "level": lg.level.value,
                    "message": _trunc(lg.message, 180),
                    "created_at": _iso(lg.created_at),
                }
                for lg in pdetail.logs[-8:]
            ],
        },
    )


def _bounded_kpis(raw_kpis: Any) -> Any:
    if isinstance(raw_kpis, dict):
        return {str(k): _bounded_scalar(v) for idx, (k, v) in enumerate(raw_kpis.items()) if idx < 12}
    if isinstance(raw_kpis, list):
        return [
            {str(k): _bounded_scalar(v) for k, v in item.items()}
            if isinstance(item, dict)
            else _bounded_scalar(item)
            for item in raw_kpis[:10]
        ]
    return _bounded_scalar(raw_kpis)


def _bounded_scalar(val: Any) -> Any:
    if isinstance(val, str):
        return _trunc(val, 160)
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, dict):
        return {str(k): _bounded_scalar(v) for idx, (k, v) in enumerate(val.items()) if idx < 8}
    if isinstance(val, list):
        return [_bounded_scalar(v) for v in val[:6]]
    return _trunc(str(val), 160)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _trunc(text: str, limit: int = MAX_TEXT_FIELD) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."
