"""Streamlit Reporting & Export Management page."""

from __future__ import annotations

import uuid
from typing import Any

import pandas as pd
import streamlit as st

from backend.database.models import ReportFormat, ReportType
from backend.reporting.report_service import (
    ReportDetail,
    ReportSummary,
    delete_report,
    export_report,
    generate_report,
    get_report,
    list_reports,
)
from backend.reporting.report_templates import REPORT_TEMPLATES
from backend.services.analytics_service import list_analytics_runs
from backend.services.anomaly_service import list_anomaly_runs
from backend.services.auth_service import AuthenticatedUser
from backend.services.cleaning_service import list_cleaning_runs
from backend.services.dataset_service import list_datasets
from backend.services.errors import PermissionDenied, ReportError, StorageError
from backend.services.pipeline_service import list_pipeline_runs
from backend.services.profiling_service import list_profiling_snapshots
from backend.services.quality_service import list_validation_runs
from frontend.ui.db import DatabaseUnavailable, call_db


def render_reporting(user: AuthenticatedUser) -> None:
    st.title("Reporting & Exports")
    st.caption(
        "Generate auditable PDF and CSV reports directly from persisted profiling, validation, "
        "cleaning, analytics, anomaly, and pipeline records."
    )

    try:
        datasets, _total_ds = call_db(list_datasets, user, limit=200, offset=0)
    except (DatabaseUnavailable, PermissionDenied, ReportError) as exc:
        st.error(str(exc))
        return

    tab_generate, tab_history = st.tabs(["Generate Report", "Report History"])

    with tab_generate:
        _render_generate_tab(user, datasets)

    with tab_history:
        try:
            history = call_db(list_reports, user, limit=100)
        except (DatabaseUnavailable, PermissionDenied, ReportError) as exc:
            st.error(str(exc))
            return
        _render_history_tab(user, history)


def _render_generate_tab(user: AuthenticatedUser, datasets: list[Any]) -> None:
    type_by_label = {tpl.display_name: rtype for rtype, tpl in REPORT_TEMPLATES.items()}
    chosen_type_label = st.selectbox(
        "Report type",
        list(type_by_label.keys()),
        key="rep_type_select",
    )
    report_type = type_by_label[chosen_type_label]
    template = REPORT_TEMPLATES[report_type]
    st.caption(template.description)

    dataset_options: dict[str, uuid.UUID | None] = {}
    if not template.requires_dataset:
        dataset_options["All accessible pipeline runs"] = None
    for ds in datasets:
        dataset_options[f"{ds.name} ({ds.original_filename}) — {str(ds.id)[:8]}"] = ds.id

    if template.requires_dataset and not dataset_options:
        st.info("No accessible datasets found. Upload or request read access to a dataset first.")
        return

    ds_labels = list(dataset_options.keys())
    default_ds_idx = 0
    remembered_ds = st.session_state.get("selected_dataset_id")
    if remembered_ds:
        for idx, ds_id in enumerate(dataset_options.values()):
            if ds_id is not None and str(ds_id) == str(remembered_ds):
                default_ds_idx = idx
                break

    col_ds, col_fmt = st.columns([2, 1])
    chosen_ds_label = col_ds.selectbox(
        "Dataset",
        ds_labels,
        index=default_ds_idx,
        key=f"rep_ds_{report_type.value}",
    )
    dataset_id = dataset_options[chosen_ds_label]
    if dataset_id is not None:
        st.session_state["selected_dataset_id"] = str(dataset_id)

    format_label = col_fmt.selectbox(
        "Primary export format",
        ["PDF", "CSV"],
        key="rep_format_select",
    )
    export_format = ReportFormat.PDF if format_label == "PDF" else ReportFormat.CSV

    source_kwargs = _render_source_selector(user, report_type, dataset_id)
    custom_title = st.text_input(
        "Report title (optional)",
        placeholder="Leave blank for automatic title",
        key="rep_custom_title",
    )

    if st.button("Generate report", type="primary", key="rep_generate_btn"):
        with st.spinner("Building report from live IDQ records and rendering export..."):
            try:
                detail = call_db(
                    generate_report,
                    user,
                    report_type=report_type,
                    dataset_id=dataset_id,
                    export_format=export_format,
                    title=custom_title.strip() or None,
                    **source_kwargs,
                )
            except (DatabaseUnavailable, PermissionDenied, ReportError, StorageError) as exc:
                st.error(str(exc))
                return

        st.session_state["reporting_selected_id"] = str(detail.summary.id)
        st.success(f"Report generated: {detail.summary.title} ({detail.summary.export_format.value.upper()})")
        _render_report_detail(user, detail, key_prefix="gen_preview")


def _render_source_selector(
    user: AuthenticatedUser,
    report_type: ReportType,
    dataset_id: uuid.UUID | None,
) -> dict[str, uuid.UUID | None]:
    kwargs: dict[str, uuid.UUID | None] = {}
    try:
        if report_type == ReportType.DATASET_PROFILING and dataset_id is not None:
            snaps = call_db(list_profiling_snapshots, user, dataset_id, limit=30)
            opts: dict[str, uuid.UUID | None] = {"Latest profiling snapshot": None}
            for sn in snaps:
                opts[f"v{sn.version_number} · {sn.row_count} rows · {sn.created_at.strftime('%Y-%m-%d %H:%M UTC')} ({str(sn.id)[:8]})"] = sn.id
            chosen = st.selectbox("Profiling snapshot", list(opts.keys()), key=f"rep_src_prof_{dataset_id}")
            kwargs["snapshot_id"] = opts[chosen]

        elif report_type == ReportType.DATA_QUALITY and dataset_id is not None:
            runs = call_db(list_validation_runs, user, dataset_id, limit=30)
            opts = {"Latest validation run": None}
            for r in runs:
                score_txt = f"{r.quality_score:.1f}%" if r.quality_score is not None else "N/A"
                opts[f"v{r.version_number} · {r.status.value} · score {score_txt} ({str(r.id)[:8]})"] = r.id
            chosen = st.selectbox("Validation run", list(opts.keys()), key=f"rep_src_qual_{dataset_id}")
            kwargs["validation_run_id"] = opts[chosen]

        elif report_type == ReportType.DATA_CLEANING and dataset_id is not None:
            runs = call_db(list_cleaning_runs, user, dataset_id, limit=30)
            opts = {"Latest cleaning run": None}
            for r in runs:
                opts[f"v{r.source_version_number} -> v{r.output_version_number or '?'} · {r.status.value} ({str(r.id)[:8]})"] = r.id
            chosen = st.selectbox("Cleaning run", list(opts.keys()), key=f"rep_src_clean_{dataset_id}")
            kwargs["cleaning_run_id"] = opts[chosen]

        elif report_type == ReportType.BUSINESS_ANALYTICS and dataset_id is not None:
            runs = call_db(list_analytics_runs, user, dataset_id, limit=30)
            opts = {"Latest analytics run": None}
            for r in runs:
                opts[f"v{r.version_number} · {r.status.value} · {r.created_at.strftime('%Y-%m-%d %H:%M UTC')} ({str(r.id)[:8]})"] = r.id
            chosen = st.selectbox("Analytics run", list(opts.keys()), key=f"rep_src_ana_{dataset_id}")
            kwargs["analytics_run_id"] = opts[chosen]

        elif report_type == ReportType.ANOMALY_DETECTION and dataset_id is not None:
            runs = call_db(list_anomaly_runs, user, dataset_id, limit=30)
            opts = {"Latest anomaly run": None}
            for r in runs:
                opts[f"v{r.version_number or '?'} · {r.anomaly_count} findings · {r.status.value} ({str(r.id)[:8]})"] = r.id
            chosen = st.selectbox("Anomaly run", list(opts.keys()), key=f"rep_src_anom_{dataset_id}")
            kwargs["anomaly_run_id"] = opts[chosen]

        elif report_type == ReportType.PIPELINE_EXECUTION:
            runs = call_db(list_pipeline_runs, user, dataset_id=dataset_id, limit=30)
            opts = {"Latest pipeline run": None}
            for r in runs:
                opts[f"{r.pipeline_name} · {r.business_status.value} · {r.created_at.strftime('%Y-%m-%d %H:%M UTC')} ({str(r.id)[:8]})"] = r.id
            chosen = st.selectbox("Pipeline run", list(opts.keys()), key=f"rep_src_pipe_{dataset_id}")
            kwargs["pipeline_run_id"] = opts[chosen]
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.warning(f"Could not list source runs: {exc}")

    return kwargs


def _render_history_tab(user: AuthenticatedUser, history: list[ReportSummary]) -> None:
    if not history:
        st.info("No generated reports yet. Create one in the Generate Report tab.")
        return

    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Title": item.title,
                    "Type": REPORT_TEMPLATES[item.report_type].display_name,
                    "Dataset": item.dataset_name or "Platform / Pipeline",
                    "Format": item.export_format.value.upper(),
                    "Status": item.status.value,
                    "Size (bytes)": item.file_size_bytes,
                    "Generated (UTC)": item.created_at.strftime("%Y-%m-%d %H:%M UTC"),
                    "Report ID": str(item.id)[:8],
                }
                for item in history
            ]
        ),
        hide_index=True,
        width="stretch",
    )

    label_map = {
        f"{item.title} [{item.export_format.value.upper()}] — {str(item.id)[:8]}": item.id
        for item in history
    }
    labels = list(label_map.keys())
    default_idx = 0
    remembered = st.session_state.get("reporting_selected_id")
    if remembered:
        for idx, rid in enumerate(label_map.values()):
            if str(rid) == str(remembered):
                default_idx = idx
                break

    chosen_label = st.selectbox("Select report to preview, export, or delete", labels, index=default_idx, key="rep_hist_select")
    selected_id = label_map[chosen_label]
    st.session_state["reporting_selected_id"] = str(selected_id)

    try:
        detail = call_db(get_report, user, selected_id)
    except (DatabaseUnavailable, PermissionDenied, ReportError) as exc:
        st.error(str(exc))
        return

    _render_report_detail(user, detail, key_prefix=f"hist_{selected_id}")

    with st.expander("Delete report", expanded=False):
        confirm = st.checkbox("Confirm delete this report", key=f"rep_del_confirm_{selected_id}")
        if st.button("Delete report", key=f"rep_del_btn_{selected_id}", disabled=not confirm):
            try:
                call_db(delete_report, user, selected_id)
                st.session_state.pop("reporting_selected_id", None)
                st.success("Report deleted.")
                st.rerun()
            except (DatabaseUnavailable, PermissionDenied, ReportError, StorageError) as exc:
                st.error(str(exc))


def _render_report_detail(user: AuthenticatedUser, detail: ReportDetail, *, key_prefix: str) -> None:
    s = detail.summary
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Report Type", REPORT_TEMPLATES[s.report_type].display_name)
    m2.metric("Status", s.status.value.upper())
    m3.metric("Primary Format", s.export_format.value.upper())
    m4.metric("Artifact Size", f"{s.file_size_bytes:,} bytes")

    st.caption(
        f"Report ID: `{s.id}` · Dataset: `{s.dataset_name or 'Platform / Pipeline'}` · "
        f"Generated by: `{s.owner_username}` · Created: `{s.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')}`"
    )
    if s.source_refs:
        st.json({"source_record_ids": s.source_refs}, expanded=False)

    # Export download buttons (rechecking RBAC via report_service.export_report)
    col_pdf, col_csv = st.columns(2)
    try:
        pdf_payload = call_db(export_report, user, s.id, export_format=ReportFormat.PDF)
        col_pdf.download_button(
            "Download PDF report",
            data=pdf_payload.data,
            file_name=pdf_payload.filename,
            mime=pdf_payload.content_type,
            key=f"{key_prefix}_dl_pdf_{s.id}",
        )
    except (DatabaseUnavailable, PermissionDenied, ReportError, StorageError) as exc:
        col_pdf.warning(f"PDF export unavailable: {exc}")

    try:
        csv_payload = call_db(export_report, user, s.id, export_format=ReportFormat.CSV)
        col_csv.download_button(
            "Download CSV export",
            data=csv_payload.data,
            file_name=csv_payload.filename,
            mime=csv_payload.content_type,
            key=f"{key_prefix}_dl_csv_{s.id}",
        )
    except (DatabaseUnavailable, PermissionDenied, ReportError, StorageError) as exc:
        col_csv.warning(f"CSV export unavailable: {exc}")

    st.subheader("Report Preview")
    for sec in detail.sections:
        badge = "Available" if sec.available else "No Data Recorded"
        with st.expander(f"{sec.title} — {badge}", expanded=True):
            if not sec.available:
                st.info(sec.summary)
                continue
            if sec.summary:
                st.write(sec.summary)
            if sec.metrics:
                metric_cols = st.columns(min(4, max(1, len(sec.metrics))))
                for idx, (label, val) in enumerate(sec.metrics):
                    metric_cols[idx % len(metric_cols)].metric(label, val)
            for tbl in sec.tables:
                st.markdown(f"**{tbl.title}**")
                if tbl.rows:
                    df_preview = _to_arrow_safe_df(tbl.columns, tbl.rows)
                    st.dataframe(df_preview, hide_index=True, width="stretch")
                else:
                    st.caption("No tabular rows in this section.")
            for note in sec.notes:
                st.caption(f"• {note}")

    if detail.limitations:
        st.warning("Limitations / Missing Sections:\n" + "\n".join(f"- {lim}" for lim in detail.limitations))


def _to_arrow_safe_df(columns: tuple[str, ...], rows: tuple[dict[str, Any], ...]) -> pd.DataFrame:
    safe_rows: list[dict[str, str]] = []
    for row in rows:
        safe_rows.append(
            {
                col: ("—" if row.get(col) is None else str(row.get(col)))
                for col in columns
            }
        )
    return pd.DataFrame(safe_rows)
