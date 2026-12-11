"""Build verified, bounded Phase 11 reports from existing IDQ services and PostgreSQL records."""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from backend.database.models import (
    CheckStatus,
    ReportFormat,
    ReportStatus,
    ReportType,
    TaskStatus,
)
from backend.reporting.report_templates import (
    REPORT_TEMPLATES,
    BuiltReport,
    ReportSection,
    ReportTable,
    redact_sensitive_text,
    sanitize_payload,
)
from backend.services.analytics_service import AnalyticsRunDetail, get_analytics_run, list_analytics_runs
from backend.services.anomaly_service import AnomalyRunDetail, get_anomaly_run, list_anomaly_runs
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset
from backend.services.cleaning_service import CleaningRunDetail, get_cleaning_run, list_cleaning_runs
from backend.services.dataset_service import DatasetDetail, get_dataset
from backend.services.errors import (
    AnalyticsError,
    AnomalyError,
    CleaningError,
    IngestionError,
    PermissionDenied,
    QualityError,
    ReportError,
)
from backend.services.pipeline_service import PipelineRunDetail, get_pipeline_run, list_pipeline_runs
from backend.services.profiling_service import (
    ProfilingSnapshotDetail,
    get_profiling_snapshot,
    list_profiling_snapshots,
)
from backend.services.quality_service import (
    ValidationRunDetail,
    get_validation_run,
    list_validation_rules,
    list_validation_runs,
)

MAX_TABLE_ROWS = 100


def build_report(
    session: Session,
    actor: AuthenticatedUser,
    *,
    report_id: uuid.UUID,
    report_type: ReportType,
    export_format: ReportFormat,
    dataset_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    snapshot_id: uuid.UUID | None = None,
    validation_run_id: uuid.UUID | None = None,
    cleaning_run_id: uuid.UUID | None = None,
    analytics_run_id: uuid.UUID | None = None,
    anomaly_run_id: uuid.UUID | None = None,
    pipeline_run_id: uuid.UUID | None = None,
    title: str | None = None,
) -> BuiltReport:
    """Assemble a `BuiltReport` strictly from existing domain services and PostgreSQL records."""
    if not actor.is_active:
        raise PermissionDenied("Active account is required to generate reports.")

    template = REPORT_TEMPLATES[report_type]
    resolved_dataset_id = dataset_id
    resolved_pipeline_detail: PipelineRunDetail | None = None

    if report_type == ReportType.PIPELINE_EXECUTION and pipeline_run_id is not None:
        resolved_pipeline_detail = get_pipeline_run(session, actor, pipeline_run_id)
        if resolved_dataset_id is not None and resolved_pipeline_detail.summary.dataset_id != resolved_dataset_id:
            raise ReportError(
                "Selected pipeline run does not belong to the chosen dataset.",
                "invalid_source_reference",
            )
        resolved_dataset_id = resolved_pipeline_detail.summary.dataset_id

    if template.requires_dataset and resolved_dataset_id is None:
        raise ReportError(
            f"{template.display_name} requires a dataset selection.",
            "dataset_required",
        )

    ds_detail: DatasetDetail | None = None
    dataset_name: str | None = None
    if resolved_dataset_id is not None:
        if not user_can_read_dataset(session, actor, resolved_dataset_id):
            raise PermissionDenied("Dataset not found or you do not have access to it.")
        ds_detail = get_dataset(session, actor, resolved_dataset_id)
        dataset_name = ds_detail.summary.name

    source_refs: dict[str, Any] = {}
    if resolved_dataset_id is not None:
        source_refs["dataset_id"] = str(resolved_dataset_id)
    if version_id is not None:
        source_refs["version_id"] = str(version_id)

    sections: list[ReportSection] = []
    limitations: list[str] = []

    if ds_detail is not None:
        sections.append(_build_dataset_overview_section(ds_detail))

    if report_type == ReportType.DATASET_PROFILING:
        sec, refs, missing_note = _build_profiling_section(
            session, actor, resolved_dataset_id, snapshot_id=snapshot_id, version_id=version_id  # type: ignore[arg-type]
        )
        sections.append(sec)
        source_refs.update(refs)
        if missing_note:
            limitations.append(missing_note)

    elif report_type == ReportType.DATA_QUALITY:
        sec, refs, missing_note = _build_quality_section(
            session, actor, resolved_dataset_id, validation_run_id=validation_run_id, version_id=version_id  # type: ignore[arg-type]
        )
        sections.append(sec)
        source_refs.update(refs)
        if missing_note:
            limitations.append(missing_note)

    elif report_type == ReportType.DATA_CLEANING:
        sec, refs, missing_note = _build_cleaning_section(
            session, actor, resolved_dataset_id, cleaning_run_id=cleaning_run_id  # type: ignore[arg-type]
        )
        sections.append(sec)
        source_refs.update(refs)
        if missing_note:
            limitations.append(missing_note)

    elif report_type == ReportType.BUSINESS_ANALYTICS:
        sec, refs, extra_limits = _build_analytics_section(
            session, actor, resolved_dataset_id, analytics_run_id=analytics_run_id, version_id=version_id  # type: ignore[arg-type]
        )
        sections.append(sec)
        source_refs.update(refs)
        limitations.extend(extra_limits)

    elif report_type == ReportType.ANOMALY_DETECTION:
        sec, refs, missing_note = _build_anomaly_section(
            session, actor, resolved_dataset_id, anomaly_run_id=anomaly_run_id, version_id=version_id  # type: ignore[arg-type]
        )
        sections.append(sec)
        source_refs.update(refs)
        if missing_note:
            limitations.append(missing_note)

    elif report_type == ReportType.PIPELINE_EXECUTION:
        sec, refs, missing_note = _build_pipeline_section(
            session,
            actor,
            dataset_id=resolved_dataset_id,
            pipeline_run_id=pipeline_run_id,
            preloaded_detail=resolved_pipeline_detail,
        )
        sections.append(sec)
        source_refs.update(refs)
        if missing_note:
            limitations.append(missing_note)

    elif report_type == ReportType.COMPREHENSIVE_DATASET:
        assert resolved_dataset_id is not None
        p_sec, p_refs, p_lim = _build_profiling_section(
            session, actor, resolved_dataset_id, snapshot_id=snapshot_id, version_id=version_id
        )
        q_sec, q_refs, q_lim = _build_quality_section(
            session, actor, resolved_dataset_id, validation_run_id=validation_run_id, version_id=version_id
        )
        c_sec, c_refs, c_lim = _build_cleaning_section(
            session, actor, resolved_dataset_id, cleaning_run_id=cleaning_run_id
        )
        a_sec, a_refs, a_lims = _build_analytics_section(
            session, actor, resolved_dataset_id, analytics_run_id=analytics_run_id, version_id=version_id
        )
        an_sec, an_refs, an_lim = _build_anomaly_section(
            session, actor, resolved_dataset_id, anomaly_run_id=anomaly_run_id, version_id=version_id
        )
        pipe_sec, pipe_refs, pipe_lim = _build_pipeline_section(
            session, actor, dataset_id=resolved_dataset_id, pipeline_run_id=pipeline_run_id
        )
        sections.extend([p_sec, q_sec, c_sec, a_sec, an_sec, pipe_sec])
        for d in (p_refs, q_refs, c_refs, a_refs, an_refs, pipe_refs):
            source_refs.update(d)
        for msg in (p_lim, q_lim, c_lim, *a_lims, an_lim, pipe_lim):
            if msg:
                limitations.append(msg)

    resolved_title = _resolve_title(title, template.display_name, dataset_name)
    now = datetime.now(timezone.utc)

    return BuiltReport(
        report_id=report_id,
        report_type=report_type,
        title=resolved_title,
        dataset_id=resolved_dataset_id,
        dataset_name=dataset_name,
        generated_at=now,
        generated_by=actor.username,
        generated_by_id=actor.id,
        status=ReportStatus.READY,
        export_format=export_format,
        source_record_ids=sanitize_payload(source_refs),
        sections=tuple(sections),
        limitations=tuple(dict.fromkeys(limitations)),
    )


def _resolve_title(raw: str | None, display_name: str, dataset_name: str | None) -> str:
    cleaned = " ".join((raw or "").split())
    if cleaned:
        return redact_sensitive_text(cleaned)[:200]
    if dataset_name:
        return redact_sensitive_text(f"{display_name} — {dataset_name}")[:200]
    return display_name[:200]


def _build_dataset_overview_section(detail: DatasetDetail) -> ReportSection:
    s = detail.summary
    latest_ver = detail.versions[-1] if detail.versions else None
    metrics = (
        ("Dataset Name", s.name),
        ("Original Filename", s.original_filename),
        ("Format", s.file_format.value.upper()),
        ("File Size (bytes)", f"{s.file_size_bytes:,}"),
        ("Status", s.status.value),
        ("Owner", s.owner_username),
        ("Latest Version", f"v{latest_ver.version_number} ({latest_ver.kind.value})" if latest_ver else "None"),
        ("Rows / Columns", f"{s.row_count if s.row_count is not None else '—'} / {s.column_count if s.column_count is not None else '—'}"),
        ("Schema Fingerprint", (s.schema_fingerprint or "—")[:20]),
        ("Uploaded At (UTC)", s.created_at.strftime("%Y-%m-%d %H:%M UTC")),
    )
    return ReportSection(
        key="dataset_overview",
        title="Dataset Overview",
        available=True,
        summary=f"Registered dataset '{s.name}' ({s.file_format.value.upper()}, {len(detail.versions)} version(s)).",
        metrics=metrics,
    )


def _build_profiling_section(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    snapshot_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> tuple[ReportSection, dict[str, Any], str | None]:
    detail: ProfilingSnapshotDetail | None = None
    if snapshot_id is not None:
        try:
            detail = get_profiling_snapshot(session, actor, dataset_id, snapshot_id)
        except IngestionError as exc:
            raise ReportError("Selected profiling snapshot was not found for this dataset.", "source_not_found") from exc
    else:
        snaps = list_profiling_snapshots(session, actor, dataset_id, limit=50)
        if version_id is not None:
            snaps = [sn for sn in snaps if sn.version_id == version_id]
        if snaps:
            detail = get_profiling_snapshot(session, actor, dataset_id, snaps[0].id)

    if detail is None:
        msg = "No profiling snapshot exists for the selected dataset/version."
        return (
            ReportSection(
                key="profiling",
                title="Dataset Profiling",
                available=False,
                summary=msg,
            ),
            {},
            msg,
        )

    s = detail.summary
    profile = detail.profile_json or {}
    ds_stats = profile.get("dataset", {})
    col_profiles = profile.get("columns", [])

    metrics = (
        ("Snapshot ID", str(s.id)),
        ("Version", f"v{s.version_number}"),
        ("Row Count", f"{s.row_count:,}"),
        ("Column Count", str(s.column_count)),
        ("Duplicate Rows", f"{s.duplicate_row_count:,} ({ds_stats.get('duplicate_row_pct', 0.0)}%)"),
        ("Total Missing %", f"{s.total_missing_pct}%"),
        ("Memory Usage (bytes)", f"{s.memory_usage_bytes:,}"),
        ("Profiled At (UTC)", s.created_at.strftime("%Y-%m-%d %H:%M UTC")),
        ("Empty / Constant Cols", f"{ds_stats.get('empty_column_count', 0)} / {ds_stats.get('constant_column_count', 0)}"),
        ("High-Card / Mixed Cols", f"{ds_stats.get('high_cardinality_column_count', 0)} / {ds_stats.get('mixed_column_count', 0)}"),
    )

    col_rows: list[dict[str, Any]] = []
    num_rows: list[dict[str, Any]] = []
    cat_rows: list[dict[str, Any]] = []

    for col in col_profiles:
        flags: list[str] = []
        if col.get("is_empty"):
            flags.append("empty")
        if col.get("is_constant"):
            flags.append("constant")
        if col.get("is_high_cardinality"):
            flags.append("high_cardinality")
        if col.get("is_mixed"):
            flags.append("mixed_types")
        date_range = col.get("date_range")
        if isinstance(date_range, dict) and date_range.get("min_date") and date_range.get("max_date"):
            flags.append(f"dates:{str(date_range['min_date'])[:10]}..{str(date_range['max_date'])[:10]}")

        col_rows.append(
            {
                "column_name": col.get("name"),
                "inferred_type": col.get("inferred_type"),
                "original_dtype": col.get("original_dtype"),
                "non_null_count": col.get("non_null_count"),
                "missing_count": col.get("missing_count"),
                "missing_pct": col.get("missing_pct"),
                "unique_count": col.get("unique_count"),
                "distinct_pct": col.get("distinct_pct"),
                "detected_patterns": ", ".join(flags) if flags else "none",
            }
        )

        num = col.get("numeric")
        if isinstance(num, dict):
            num_rows.append(
                {
                    "column": col.get("name"),
                    "count": num.get("count"),
                    "min": num.get("min"),
                    "max": num.get("max"),
                    "mean": num.get("mean"),
                    "median": num.get("median"),
                    "std": num.get("std"),
                    "q25": num.get("q25"),
                    "q75": num.get("q75"),
                    "outlier_count": num.get("outlier_count"),
                    "outlier_pct": num.get("outlier_pct"),
                }
            )

        cat = col.get("categorical")
        if isinstance(cat, dict):
            top_vals = cat.get("top_values") or []
            top_formatted = "; ".join(
                f"{item.get('value')} ({item.get('count')}, {item.get('pct')}%)"
                for item in top_vals[:5]
            )
            cat_rows.append(
                {
                    "column": col.get("name"),
                    "unique_count": col.get("unique_count"),
                    "top_values": top_formatted or "—",
                    "other_count": cat.get("other_count", 0),
                }
            )

    tables: list[ReportTable] = [
        _bounded_table(
            "Column Profile & Missingness Summary",
            (
                "column_name",
                "inferred_type",
                "original_dtype",
                "non_null_count",
                "missing_count",
                "missing_pct",
                "unique_count",
                "distinct_pct",
                "detected_patterns",
            ),
            col_rows,
        )
    ]
    if num_rows:
        tables.append(
            _bounded_table(
                "Numeric Column Statistics",
                ("column", "count", "min", "max", "mean", "median", "std", "q25", "q75", "outlier_count", "outlier_pct"),
                num_rows,
            )
        )
    if cat_rows:
        tables.append(
            _bounded_table(
                "Categorical Column Summaries",
                ("column", "unique_count", "top_values", "other_count"),
                cat_rows,
            )
        )

    section = ReportSection(
        key="profiling",
        title="Dataset Profiling",
        available=True,
        summary=(
            f"Profiled v{s.version_number}: {s.row_count:,} row(s), {s.column_count} column(s), "
            f"{s.total_missing_pct}% missing cells, {s.duplicate_row_count:,} duplicate row(s)."
        ),
        metrics=metrics,
        tables=tuple(tables),
    )
    refs = {"profiling_snapshot_id": str(s.id), "profiling_version_id": str(s.version_id)}
    return section, refs, None


def _build_quality_section(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    validation_run_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> tuple[ReportSection, dict[str, Any], str | None]:
    detail: ValidationRunDetail | None = None
    if validation_run_id is not None:
        try:
            detail = get_validation_run(session, actor, dataset_id, validation_run_id)
        except QualityError as exc:
            raise ReportError("Selected validation run was not found for this dataset.", "source_not_found") from exc
    else:
        runs = list_validation_runs(session, actor, dataset_id, limit=50)
        if version_id is not None:
            runs = [r for r in runs if r.version_id == version_id]
        if runs:
            detail = get_validation_run(session, actor, dataset_id, runs[0].id)

    if detail is None:
        msg = "No data quality validation runs exist for the selected dataset/version."
        return (
            ReportSection(
                key="data_quality",
                title="Data Quality Validation",
                available=False,
                summary=msg,
            ),
            {},
            msg,
        )

    s = detail.summary
    rules = list_validation_rules(session, actor, dataset_id)
    rule_col_map = {r.id: r.column_name for r in rules}

    total_rules = s.passed_count + s.failed_count + s.warning_count + s.skipped_count + s.unavailable_count
    non_passing = s.failed_count + s.warning_count
    active_evaluated = s.passed_count + non_passing
    failure_pct = round((non_passing / total_rules) * 100.0, 2) if total_rules > 0 else None
    active_failure_pct = round((non_passing / active_evaluated) * 100.0, 2) if active_evaluated > 0 else None

    score_label = f"{s.quality_score:.2f}%" if s.quality_score is not None else "N/A (not computable)"
    metrics = (
        ("Validation Run ID", str(s.id)),
        ("Version", f"v{s.version_number}"),
        ("Run Status", s.status.value),
        ("Overall Quality Score", score_label),
        ("Has Critical Failure", "Yes" if s.has_critical_failure else "No"),
        ("Total Rules Evaluated", str(total_rules)),
        ("Passed / Failed / Warning", f"{s.passed_count} / {s.failed_count} / {s.warning_count}"),
        ("Skipped / Unavailable", f"{s.skipped_count} / {s.unavailable_count}"),
        (
            "Failure Rate %",
            f"{failure_pct}% overall ({active_failure_pct}% active)"
            if failure_pct is not None and active_failure_pct is not None
            else "N/A",
        ),
        ("Engine Mode", str(s.summary_json.get("engine_mode", "auto"))),
        ("Started At (UTC)", _fmt_dt(s.started_at)),
        ("Finished At (UTC)", _fmt_dt(s.finished_at or s.created_at)),
    )

    tables: list[ReportTable] = []
    dim_scores = s.summary_json.get("dimension_scores") or {}
    if isinstance(dim_scores, dict) and dim_scores:
        dim_rows = [
            {
                "dimension": dim_name,
                "score": info.get("score") if isinstance(info, dict) else info,
                "passed": info.get("passed") if isinstance(info, dict) else None,
                "failed": info.get("failed") if isinstance(info, dict) else None,
                "warning": info.get("warning") if isinstance(info, dict) else None,
                "total_weight": info.get("total_weight") if isinstance(info, dict) else None,
            }
            for dim_name, info in sorted(dim_scores.items())
        ]
        tables.append(
            _bounded_table(
                "Quality Dimension Scores",
                ("dimension", "score", "passed", "failed", "warning", "total_weight"),
                dim_rows,
            )
        )

    issue_rows: list[dict[str, Any]] = []
    finding_rows: list[dict[str, Any]] = []
    for res in detail.results:
        d = res.details_json or {}
        col_name = (
            (rule_col_map.get(res.rule_id) if res.rule_id else None)
            or d.get("column")
            or (",".join(str(x) for x in d["subset"]) if isinstance(d.get("subset"), list) and d.get("subset") else None)
            or "<dataset>"
        )
        reason = d.get("reason") or d.get("message") or ""
        row_entry = {
            "rule_name": res.rule_name,
            "column_name": col_name,
            "dimension": res.dimension.value,
            "severity": res.severity.value,
            "weight": res.weight,
            "status": res.status.value,
            "failed_row_count": res.failed_row_count,
            "details": str(reason)[:240] if reason else ("Passed" if res.status == CheckStatus.PASSED else res.status.value),
        }
        finding_rows.append(row_entry)
        if res.status in {CheckStatus.FAILED, CheckStatus.WARNING}:
            issue_rows.append(row_entry)

    if issue_rows:
        tables.append(
            _bounded_table(
                "Critical & Warning Issues",
                ("rule_name", "column_name", "dimension", "severity", "status", "failed_row_count", "details"),
                issue_rows,
            )
        )
    if finding_rows:
        tables.append(
            _bounded_table(
                "Column-Level & Rule Evaluation Findings",
                ("rule_name", "column_name", "dimension", "severity", "weight", "status", "failed_row_count", "details"),
                finding_rows,
            )
        )

    section = ReportSection(
        key="data_quality",
        title="Data Quality Validation",
        available=True,
        summary=(
            f"Validation v{s.version_number} ({s.status.value}): score={score_label}, "
            f"{s.passed_count} passed, {s.failed_count} failed, {s.warning_count} warnings, "
            f"critical_failure={s.has_critical_failure}."
        ),
        metrics=metrics,
        tables=tuple(tables),
    )
    refs = {"validation_run_id": str(s.id), "validation_version_id": str(s.version_id)}
    return section, refs, None


def _build_cleaning_section(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    cleaning_run_id: uuid.UUID | None = None,
) -> tuple[ReportSection, dict[str, Any], str | None]:
    detail: CleaningRunDetail | None = None
    if cleaning_run_id is not None:
        try:
            detail = get_cleaning_run(session, actor, dataset_id, cleaning_run_id)
        except CleaningError as exc:
            raise ReportError("Selected cleaning run was not found for this dataset.", "source_not_found") from exc
    else:
        runs = list_cleaning_runs(session, actor, dataset_id, limit=1)
        if runs:
            detail = get_cleaning_run(session, actor, dataset_id, runs[0].id)

    if detail is None:
        msg = "No cleaning runs have been executed for this dataset."
        return (
            ReportSection(
                key="data_cleaning",
                title="Data Cleaning",
                available=False,
                summary=msg,
            ),
            {},
            msg,
        )

    s = detail.summary
    cfg = s.config_json or {}
    cols_in = cfg.get("columns_in")
    cols_out = cfg.get("columns_out")
    cols_removed = cfg.get("columns_removed")
    if isinstance(cols_removed, list):
        cols_removed_count: int | None = len(cols_removed)
    elif isinstance(cols_removed, (int, float)):
        cols_removed_count = int(cols_removed)
    else:
        cols_removed_count = None
    missing_before = cfg.get("missing_cells_before")
    missing_after = cfg.get("missing_cells_after")
    dup_before = cfg.get("duplicate_rows_before")
    dup_after = cfg.get("duplicate_rows_after")

    metrics = (
        ("Cleaning Run ID", str(s.id)),
        ("Status", s.status.value),
        ("Approved", "Yes" if s.approved else "No"),
        ("Source -> Output Version", f"v{s.source_version_number} -> v{s.output_version_number}" if s.output_version_number else f"v{s.source_version_number} -> None"),
        ("Rows In / Out", f"{s.rows_in if s.rows_in is not None else '—'} / {s.rows_out if s.rows_out is not None else '—'}"),
        ("Rows Modified / Removed", f"{s.rows_modified if s.rows_modified is not None else '—'} / {s.rows_removed if s.rows_removed is not None else '—'}"),
        ("Missing Cells Before -> After", f"{missing_before if missing_before is not None else '—'} -> {missing_after if missing_after is not None else '—'}"),
        ("Duplicates Before -> After", f"{dup_before if dup_before is not None else '—'} -> {dup_after if dup_after is not None else '—'}"),
        ("Started At (UTC)", _fmt_dt(s.started_at)),
        ("Finished At (UTC)", _fmt_dt(s.finished_at or s.created_at)),
    )

    before_after_rows: list[dict[str, Any]] = [
        {
            "metric": "Rows",
            "before": s.rows_in,
            "after": s.rows_out,
            "change": (s.rows_out - s.rows_in) if s.rows_in is not None and s.rows_out is not None else None,
        },
        {
            "metric": "Columns",
            "before": cols_in,
            "after": cols_out,
            "change": (
                (cols_out - cols_in)
                if cols_in is not None and cols_out is not None
                else (-cols_removed_count if cols_removed_count is not None else None)
            ),
        },
        {
            "metric": "Missing Cells",
            "before": missing_before,
            "after": missing_after,
            "change": (missing_after - missing_before) if missing_before is not None and missing_after is not None else None,
        },
        {
            "metric": "Duplicate Rows",
            "before": dup_before,
            "after": dup_after,
            "change": (dup_after - dup_before) if dup_before is not None and dup_after is not None else None,
        },
    ]

    op_rows: list[dict[str, Any]] = []
    affected_columns: set[str] = set()
    for op in detail.operations:
        op_cfg = op.config_json or {}
        cols_list = _extract_op_columns(op_cfg)
        affected_columns.update(cols_list)
        op_rows.append(
            {
                "sequence": op.sequence,
                "operation_type": op.operation_type,
                "columns_affected": ", ".join(cols_list) if cols_list else "dataset-wide",
                "rows_affected": op.rows_affected,
                "status": op.status.value,
                "summary": str(op_cfg.get("summary") or op_cfg.get("error") or "")[:200],
            }
        )

    tables = [
        _bounded_table(
            "Before vs After Cleaning Statistics",
            ("metric", "before", "after", "change"),
            before_after_rows,
        )
    ]
    if op_rows:
        tables.append(
            _bounded_table(
                "Cleaning Operations Performed",
                ("sequence", "operation_type", "columns_affected", "rows_affected", "status", "summary"),
                op_rows,
            )
        )

    notes: list[str] = []
    if affected_columns:
        notes.append(f"Targeted columns across operations: {', '.join(sorted(affected_columns))}.")

    section = ReportSection(
        key="data_cleaning",
        title="Data Cleaning",
        available=True,
        summary=(
            f"Cleaning run ({s.status.value}): rows {s.rows_in} -> {s.rows_out}, "
            f"modified={s.rows_modified}, removed={s.rows_removed}."
        ),
        metrics=metrics,
        tables=tuple(tables),
        notes=tuple(notes),
    )
    refs: dict[str, Any] = {"cleaning_run_id": str(s.id), "cleaning_source_version_id": str(s.source_version_id)}
    if s.output_version_id is not None:
        refs["cleaning_output_version_id"] = str(s.output_version_id)
    return section, refs, None


def _build_analytics_section(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    analytics_run_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> tuple[ReportSection, dict[str, Any], list[str]]:
    detail: AnalyticsRunDetail | None = None
    if analytics_run_id is not None:
        try:
            detail = get_analytics_run(session, actor, dataset_id, analytics_run_id)
        except AnalyticsError as exc:
            raise ReportError("Selected analytics run was not found for this dataset.", "source_not_found") from exc
    else:
        runs = list_analytics_runs(session, actor, dataset_id, limit=50)
        if version_id is not None:
            runs = [r for r in runs if r.version_id == version_id]
        if runs:
            detail = get_analytics_run(session, actor, dataset_id, runs[0].id)

    if detail is None:
        msg = "No business analytics runs exist for the selected dataset/version."
        return (
            ReportSection(
                key="business_analytics",
                title="Business Analytics & KPIs",
                available=False,
                summary=msg,
            ),
            {},
            [msg],
        )

    s = detail.summary
    metrics_payload = detail.metrics or {}
    eda = metrics_payload.get("eda") or {}
    kpi_root = metrics_payload.get("kpis") or {}
    kpi_dict = kpi_root.get("kpis") or {}
    breakdowns = kpi_root.get("breakdowns") or {}
    unavailable = kpi_root.get("unavailable") or []
    groupby_rows = metrics_payload.get("groupby") or []
    trend_rows = metrics_payload.get("trend") or []

    metrics = (
        ("Analytics Run ID", str(s.id)),
        ("Version", f"v{s.version_number}"),
        ("Status", s.status.value),
        ("Analyzed Rows", str(eda.get("row_count", "—"))),
        ("Analyzed Columns", str(eda.get("column_count", "—"))),
        ("Missing % / Duplicates", f"{eda.get('total_missing_pct', '—')}% / {eda.get('duplicate_row_count', '—')}"),
        ("Computed KPIs", str(len(kpi_dict))),
        ("Unavailable KPIs", str(len(unavailable))),
        ("Started At (UTC)", _fmt_dt(s.started_at)),
        ("Finished At (UTC)", _fmt_dt(s.finished_at or s.created_at)),
    )

    tables: list[ReportTable] = []
    if isinstance(kpi_dict, dict) and kpi_dict:
        kpi_rows = [
            {
                "kpi_key": k,
                "label": v.get("label", k) if isinstance(v, dict) else k,
                "value": v.get("value") if isinstance(v, dict) else v,
                "formula": v.get("formula", "") if isinstance(v, dict) else "",
            }
            for k, v in kpi_dict.items()
        ]
        tables.append(
            _bounded_table("Computed KPI Summary", ("kpi_key", "label", "value", "formula"), kpi_rows)
        )

    num_eda = eda.get("numeric_summary") or []
    if isinstance(num_eda, list) and num_eda:
        tables.append(
            _bounded_table(
                "Descriptive Numeric EDA Summary",
                ("column", "count", "mean", "median", "std", "min", "p10", "q25", "q75", "p90", "max", "skewness"),
                num_eda,
            )
        )

    if isinstance(groupby_rows, list) and groupby_rows:
        gb_cols = tuple(groupby_rows[0].keys()) if isinstance(groupby_rows[0], dict) else ("value",)
        tables.append(_bounded_table("Grouped Aggregation Results", gb_cols, groupby_rows))

    if isinstance(breakdowns, dict):
        for b_key, b_rows in breakdowns.items():
            if isinstance(b_rows, list) and b_rows and isinstance(b_rows[0], dict):
                b_cols = tuple(b_rows[0].keys())
                tables.append(_bounded_table(f"Breakdown: {b_key}", b_cols, b_rows))

    if isinstance(trend_rows, list) and trend_rows and isinstance(trend_rows[0], dict):
        t_cols = tuple(trend_rows[0].keys())
        tables.append(_bounded_table("Observed Time Trend", t_cols, trend_rows))

    if isinstance(unavailable, list) and unavailable:
        tables.append(
            _bounded_table(
                "Unavailable KPIs & Missing Mappings",
                ("kpi", "reason"),
                [{"kpi": item.get("kpi"), "reason": item.get("reason")} for item in unavailable if isinstance(item, dict)],
            )
        )

    # Factual insights strictly derived from persisted outputs
    notes: list[str] = []
    if isinstance(kpi_dict, dict):
        for k, v in list(kpi_dict.items())[:5]:
            if isinstance(v, dict):
                notes.append(f"Observed KPI '{v.get('label', k)}': {v.get('value')} (formula: {v.get('formula', '—')}).")
    if isinstance(breakdowns, dict):
        for b_key, b_rows in breakdowns.items():
            if isinstance(b_rows, list) and b_rows and isinstance(b_rows[0], dict):
                top_row = b_rows[0]
                notes.append(f"Highest entry in breakdown '{b_key}': {top_row}.")
    effective_trend = trend_rows if trend_rows else (breakdowns.get("monthly_revenue") if isinstance(breakdowns, dict) else None)
    if isinstance(effective_trend, list) and len(effective_trend) >= 2:
        first_p, last_p = effective_trend[0], effective_trend[-1]
        notes.append(
            f"Observed trend spans {len(effective_trend)} period(s) from "
            f"{first_p.get('period')} (value={first_p.get('value')}) to "
            f"{last_p.get('period')} (value={last_p.get('value')})."
        )

    extra_limits: list[str] = []
    if unavailable:
        extra_limits.append(
            f"{len(unavailable)} analytical KPI/breakdown check(s) were unavailable due to unmapped or missing columns."
        )

    section = ReportSection(
        key="business_analytics",
        title="Business Analytics & KPIs",
        available=True,
        summary=f"Analytics run v{s.version_number} ({s.status.value}): {len(kpi_dict)} KPI(s) computed across {eda.get('row_count', 0)} row(s).",
        metrics=metrics,
        tables=tuple(tables),
        notes=tuple(notes),
    )
    refs = {"analytics_run_id": str(s.id), "analytics_version_id": str(s.version_id)}
    return section, refs, extra_limits


def _build_anomaly_section(
    session: Session,
    actor: AuthenticatedUser,
    dataset_id: uuid.UUID,
    *,
    anomaly_run_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> tuple[ReportSection, dict[str, Any], str | None]:
    detail: AnomalyRunDetail | None = None
    if anomaly_run_id is not None:
        try:
            detail = get_anomaly_run(session, actor, dataset_id, anomaly_run_id)
        except AnomalyError as exc:
            raise ReportError("Selected anomaly run was not found for this dataset.", "source_not_found") from exc
    else:
        runs = list_anomaly_runs(session, actor, dataset_id, limit=50)
        if version_id is not None:
            runs = [r for r in runs if r.version_id == version_id]
        if runs:
            detail = get_anomaly_run(session, actor, dataset_id, runs[0].id)

    if detail is None:
        msg = "No anomaly detection runs exist for the selected dataset/version."
        return (
            ReportSection(
                key="anomaly_detection",
                title="Anomaly Detection",
                available=False,
                summary=msg,
            ),
            {},
            msg,
        )

    s = detail.summary
    sev_counts = dict((s.summary_json or {}).get("severity_counts") or {})
    if not sev_counts:
        counts_by_sev: dict[str, int] = {"low": 0, "medium": 0, "high": 0, "critical": 0}
        for item in detail.anomalies:
            counts_by_sev[item.severity.value] = counts_by_sev.get(item.severity.value, 0) + 1
        sev_counts = counts_by_sev

    cfg = s.config_json or {}
    enabled_detectors = [
        k.removeprefix("enable_")
        for k, v in cfg.items()
        if k.startswith("enable_") and v is True
    ]
    observed_methods = sorted({a.method.value for a in detail.anomalies})
    method_label = ", ".join(observed_methods or enabled_detectors) or "configured"

    metrics = (
        ("Anomaly Run ID", str(s.id)),
        ("Version", f"v{s.version_number}" if s.version_number is not None else "—"),
        ("Status", s.status.value),
        ("Total Anomalies", str(s.anomaly_count)),
        ("Methods", method_label),
        ("Drift Compared", "Yes" if (s.summary_json or {}).get("drift_compared") else "No"),
        ("Critical / High", f"{sev_counts.get('critical', 0)} / {sev_counts.get('high', 0)}"),
        ("Medium / Low", f"{sev_counts.get('medium', 0)} / {sev_counts.get('low', 0)}"),
        ("Started At (UTC)", _fmt_dt(s.started_at)),
        ("Finished At (UTC)", _fmt_dt(s.finished_at or s.created_at)),
    )

    sev_rows = [
        {"severity": sev, "count": int(sev_counts.get(sev, 0))}
        for sev in ("critical", "high", "medium", "low")
    ]

    col_buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "methods": set(), "severities": set()}
    )
    record_rows: list[dict[str, Any]] = []
    for a in detail.anomalies:
        col_label = a.column_name or "<dataset>"
        bucket = col_buckets[col_label]
        bucket["count"] += 1
        bucket["methods"].add(a.method.value)
        bucket["severities"].add(a.severity.value)
        record_rows.append(
            {
                "column_name": col_label,
                "method": a.method.value,
                "severity": a.severity.value,
                "observed_value": a.observed_value,
                "anomaly_score": a.anomaly_score,
                "is_data_error": a.is_data_error,
                "explanation": a.explanation[:200],
                "detected_at": _fmt_dt(a.detected_at),
            }
        )

    affected_col_rows = [
        {
            "column_name": col_name,
            "anomaly_count": info["count"],
            "methods": ", ".join(sorted(info["methods"])),
            "severities": ", ".join(sorted(info["severities"])),
        }
        for col_name, info in sorted(col_buckets.items(), key=lambda pair: (-pair[1]["count"], pair[0]))
    ]

    tables = [
        _bounded_table("Severity Distribution", ("severity", "count"), sev_rows),
    ]
    if affected_col_rows:
        tables.append(
            _bounded_table("Affected Columns Summary", ("column_name", "anomaly_count", "methods", "severities"), affected_col_rows)
        )
    if record_rows:
        tables.append(
            _bounded_table(
                "Anomaly Findings Sample",
                ("column_name", "method", "severity", "observed_value", "anomaly_score", "is_data_error", "explanation", "detected_at"),
                record_rows,
            )
        )

    section = ReportSection(
        key="anomaly_detection",
        title="Anomaly Detection",
        available=True,
        summary=f"Anomaly run ({s.status.value}): {s.anomaly_count} finding(s) across {len(affected_col_rows)} column(s)/scope(s).",
        metrics=metrics,
        tables=tuple(tables),
    )
    refs: dict[str, Any] = {"anomaly_run_id": str(s.id)}
    if s.version_id is not None:
        refs["anomaly_version_id"] = str(s.version_id)
    return section, refs, None


def _build_pipeline_section(
    session: Session,
    actor: AuthenticatedUser,
    *,
    dataset_id: uuid.UUID | None = None,
    pipeline_run_id: uuid.UUID | None = None,
    preloaded_detail: PipelineRunDetail | None = None,
) -> tuple[ReportSection, dict[str, Any], str | None]:
    detail: PipelineRunDetail | None = preloaded_detail
    if detail is None:
        if pipeline_run_id is not None:
            detail = get_pipeline_run(session, actor, pipeline_run_id)
        else:
            runs = list_pipeline_runs(session, actor, dataset_id=dataset_id, limit=1)
            if runs:
                detail = get_pipeline_run(session, actor, runs[0].id)

    if detail is None:
        msg = "No pipeline execution runs exist for the selected scope."
        return (
            ReportSection(
                key="pipeline_execution",
                title="Pipeline Execution",
                available=False,
                summary=msg,
            ),
            {},
            msg,
        )

    s = detail.summary
    failed_tasks = [t for t in detail.tasks if t.status == TaskStatus.FAILED]
    retried_tasks = [t for t in detail.tasks if t.try_number > 1 or t.status == TaskStatus.UP_FOR_RETRY]
    total_retries = sum(max(0, t.try_number - 1) for t in detail.tasks)

    metrics = (
        ("Pipeline Name", s.pipeline_name),
        ("Pipeline Run ID", str(s.id)),
        ("Overall Status", s.business_status.value),
        ("Airflow DAG / Run", f"{s.airflow_dag_id or '—'} / {s.airflow_dag_run_id or '—'}"),
        ("Started At (UTC)", _fmt_dt(s.started_at)),
        ("Finished At (UTC)", _fmt_dt(s.finished_at)),
        ("Duration (seconds)", f"{s.duration_seconds:.2f}" if s.duration_seconds is not None else "—"),
        ("Tasks / Failed / Retries", f"{len(detail.tasks)} / {len(failed_tasks)} / {total_retries}"),
        ("Error Summary", redact_sensitive_text(s.error_message or "None")[:180]),
    )

    task_rows = [
        {
            "task_id": t.task_id,
            "status": t.status.value,
            "try_number": t.try_number,
            "retried": t.try_number > 1,
            "started_at": _fmt_dt(t.started_at),
            "finished_at": _fmt_dt(t.finished_at),
            "duration_seconds": t.duration_seconds,
            "error_message": redact_sensitive_text(t.error_message or "")[:200] if t.error_message else None,
        }
        for t in detail.tasks
    ]

    tables: list[ReportTable] = []
    if task_rows:
        tables.append(
            _bounded_table(
                "Pipeline Task Statuses",
                ("task_id", "status", "try_number", "retried", "started_at", "finished_at", "duration_seconds", "error_message"),
                task_rows,
            )
        )

    failed_or_retry_rows = [r for r in task_rows if r["status"] == TaskStatus.FAILED.value or r["retried"]]
    if failed_or_retry_rows:
        tables.append(
            _bounded_table(
                "Failed & Retried Task Details",
                ("task_id", "status", "try_number", "duration_seconds", "error_message"),
                failed_or_retry_rows,
            )
        )

    err_logs = [
        {
            "timestamp": _fmt_dt(lg.created_at),
            "level": lg.level.value,
            "message": redact_sensitive_text(lg.message)[:240],
        }
        for lg in detail.logs
        if lg.level.value in {"error", "warning"}
    ]
    if err_logs:
        tables.append(_bounded_table("Pipeline Error & Warning Logs", ("timestamp", "level", "message"), err_logs))

    section = ReportSection(
        key="pipeline_execution",
        title="Pipeline Execution",
        available=True,
        summary=(
            f"Pipeline '{s.pipeline_name}' run {str(s.id)[:8]} ({s.business_status.value}): "
            f"{len(detail.tasks)} task(s), {len(failed_tasks)} failed, {len(retried_tasks)} retried."
        ),
        metrics=metrics,
        tables=tuple(tables),
    )
    refs: dict[str, Any] = {
        "pipeline_id": str(s.pipeline_id),
        "pipeline_run_id": str(s.id),
        "dataset_id": str(s.dataset_id),
    }
    if s.airflow_dag_run_id:
        refs["airflow_dag_run_id"] = s.airflow_dag_run_id
    return section, refs, None


def _bounded_table(title: str, columns: tuple[str, ...], rows: list[dict[str, Any]]) -> ReportTable:
    clean_rows = tuple(sanitize_payload(r) for r in rows[:MAX_TABLE_ROWS])
    return ReportTable(
        title=title,
        columns=columns,
        rows=clean_rows,
        truncated=len(rows) > MAX_TABLE_ROWS,
        total_rows=len(rows),
    )


def _extract_op_columns(op_cfg: dict[str, Any]) -> list[str]:
    cols: list[str] = []
    for key in ("columns", "subset"):
        raw = op_cfg.get(key)
        if isinstance(raw, list):
            cols.extend(str(item) for item in raw if item is not None)
    single = op_cfg.get("column")
    if isinstance(single, str) and single.strip():
        cols.append(single.strip())
    return list(dict.fromkeys(cols))


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
