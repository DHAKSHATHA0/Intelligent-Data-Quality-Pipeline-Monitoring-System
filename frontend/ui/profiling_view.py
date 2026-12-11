"""Automated data profiling and historical snapshot comparison view."""

from __future__ import annotations

import uuid
from typing import Any

import plotly.graph_objects as go
import streamlit as st

from backend.services.auth_service import AuthenticatedUser
from backend.services.dataset_service import get_dataset, list_datasets
from backend.services.errors import IngestionError, PermissionDenied, StorageError
from backend.services.profiling_service import (
    ProfilingSnapshotSummary,
    compare_profiling_snapshots,
    get_profiling_snapshot,
    list_profiling_snapshots,
    run_profiling,
)
from frontend.ui.db import DatabaseUnavailable, call_db

_FOREST = "#1B4332"
_SAGE = "#52B788"
_AMBER = "#D97706"


def render_profiling(user: AuthenticatedUser) -> None:
    st.title("Data Profiling")
    st.caption(
        "Profile registered datasets without modifying original files. "
        "Snapshots are stored in PostgreSQL for historical comparison."
    )

    try:
        items, total = call_db(list_datasets, user, limit=200, offset=0)
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return

    if total == 0:
        st.info("No accessible datasets found. Register a dataset first on Datasets -> Upload Dataset.")
        return

    options = {f"{item.name} ({item.original_filename}) — {str(item.id)[:8]}": item.id for item in items}
    labels = list(options.keys())
    default_idx = 0
    remembered = st.session_state.get("selected_dataset_id")
    if remembered:
        for idx, ds_id in enumerate(options.values()):
            if str(ds_id) == str(remembered):
                default_idx = idx
                break

    selected_label = st.selectbox("Dataset", labels, index=default_idx, key="profiling_dataset_select")
    dataset_id = options[selected_label]
    st.session_state["selected_dataset_id"] = str(dataset_id)

    try:
        detail = call_db(get_dataset, user, dataset_id)
        snapshots = call_db(list_profiling_snapshots, user, dataset_id)
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.error(str(exc))
        return

    action_col, info_col = st.columns([1, 3])
    if action_col.button(
        "Run profiling",
        type="primary",
        disabled=not detail.can_write,
        key=f"run_profiling_btn_{dataset_id}",
    ):
        with st.spinner("Computing dataset profile..."):
            try:
                created = call_db(run_profiling, user, dataset_id)
            except (DatabaseUnavailable, PermissionDenied, IngestionError, StorageError) as exc:
                st.error(str(exc))
                return
        st.session_state["selected_snapshot_id"] = str(created.summary.id)
        st.success(f"Profiling snapshot saved ({str(created.summary.id)[:8]}).")
        st.rerun()

    if not detail.can_write:
        info_col.caption("You have read-only access to this dataset. Ask the owner for write access to run profiling.")
    else:
        info_col.caption(
            f"Format: {detail.summary.file_format.value.upper()} | "
            f"Versions: {len(detail.versions)} | Saved snapshots: {len(snapshots)}"
        )

    if not snapshots:
        st.info("No profiling snapshots have been saved for this dataset yet. Click 'Run profiling' to create one.")
        return

    snap_options = {
        f"{snap.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} · v{snap.version_number} · "
        f"{snap.row_count:,} rows ({str(snap.id)[:8]})": snap
        for snap in snapshots
    }
    snap_labels = list(snap_options.keys())
    snap_default = 0
    remembered_snap = st.session_state.get("selected_snapshot_id")
    if remembered_snap:
        for idx, snap in enumerate(snap_options.values()):
            if str(snap.id) == str(remembered_snap):
                snap_default = idx
                break

    chosen_snap_label = st.selectbox("Snapshot", snap_labels, index=snap_default, key=f"snap_select_{dataset_id}")
    chosen_snap = snap_options[chosen_snap_label]
    st.session_state["selected_snapshot_id"] = str(chosen_snap.id)

    try:
        snap_detail = call_db(get_profiling_snapshot, user, dataset_id, chosen_snap.id)
    except (DatabaseUnavailable, PermissionDenied, IngestionError) as exc:
        st.error(str(exc))
        return

    tab_overview, tab_columns, tab_compare = st.tabs(
        ["Snapshot Summary", "Column Inspector", "Compare Snapshots"]
    )
    with tab_overview:
        _render_snapshot_summary(snap_detail.profile_json)
    with tab_columns:
        _render_column_inspector(snap_detail.profile_json)
    with tab_compare:
        _render_snapshot_comparison(user, dataset_id, snapshots)


def _render_snapshot_summary(profile: dict[str, Any]) -> None:
    ds = profile.get("dataset", {})
    cols = profile.get("columns", [])

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Rows", f"{ds.get('row_count', 0):,}")
    c2.metric("Columns", f"{ds.get('column_count', 0):,}")
    c3.metric("Duplicate rows", f"{ds.get('duplicate_row_count', 0):,} ({ds.get('duplicate_row_pct', 0.0)}%)")
    c4.metric("Memory usage", _format_bytes(int(ds.get("memory_usage_bytes", 0))))

    f1, f2, f3, f4 = st.columns(4)
    f1.metric("Missing cells", f"{ds.get('total_missing_pct', 0.0)}%")
    f2.metric("Empty columns", ds.get("empty_column_count", 0))
    f3.metric("Constant columns", ds.get("constant_column_count", 0))
    f4.metric("High-cardinality cols", ds.get("high_cardinality_column_count", 0))

    if cols:
        st.subheader("Column summary")
        st.dataframe(
            [
                {
                    "Column": col["name"],
                    "Original dtype": col["original_dtype"],
                    "Inferred type": col["inferred_type"],
                    "Missing": col["missing_count"],
                    "Missing %": col["missing_pct"],
                    "Unique": col["unique_count"],
                    "Distinct %": col["distinct_pct"],
                    "Flags": _column_flags(col),
                }
                for col in cols
            ],
            hide_index=True,
            width="stretch",
        )

        missing_fig = go.Figure(
            data=[
                go.Bar(
                    x=[c["name"] for c in cols],
                    y=[c["missing_pct"] for c in cols],
                    marker_color=[_AMBER if c["missing_pct"] > 0 else _SAGE for c in cols],
                )
            ]
        )
        missing_fig.update_layout(
            title="Missing value percentage by column",
            xaxis_title="Column",
            yaxis_title="Missing (%)",
            yaxis_range=[0, 100],
            paper_bgcolor="#FFFDF8",
            plot_bgcolor="#FFFDF8",
            margin=dict(l=20, r=20, t=45, b=20),
            height=320,
        )
        st.plotly_chart(missing_fig, use_container_width=True)


def _render_column_inspector(profile: dict[str, Any]) -> None:
    cols = profile.get("columns", [])
    if not cols:
        st.info("This dataset snapshot has no columns.")
        return

    col_map = {col["name"]: col for col in cols}
    selected_col = st.selectbox("Column", list(col_map.keys()), key="profiling_col_select")
    col = col_map[selected_col]

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Inferred type", col["inferred_type"])
    m2.metric("Missing", f"{col['missing_count']:,} ({col['missing_pct']}%)")
    m3.metric("Unique", f"{col['unique_count']:,} ({col['distinct_pct']}%)")
    m4.metric("Flags", _column_flags(col) or "None")

    num = col.get("numeric")
    if num:
        st.subheader("Numeric statistics & IQR outliers")
        st.write(
            {
                "Count": num["count"],
                "Min": num["min"],
                "Q25": num["q25"],
                "Median (Q50)": num["median"],
                "Mean": num["mean"],
                "Q75": num["q75"],
                "Max": num["max"],
                "Std dev": num["std"],
                "IQR": num["iqr"],
                "IQR fences": f"[{num['lower_fence']}, {num['upper_fence']}]",
                "IQR outliers": f"{num['outlier_count']} ({num['outlier_pct']}%)",
            }
        )
        hist = num.get("histogram", {})
        edges = hist.get("bins", [])
        counts = hist.get("counts", [])
        if counts and len(edges) >= 2:
            labels = [f"{edges[i]:.2f}–{edges[i + 1]:.2f}" for i in range(len(counts))]
            fig = go.Figure(data=[go.Bar(x=labels, y=counts, marker_color=_FOREST)])
            fig.update_layout(
                title=f"Distribution of {col['name']}",
                xaxis_title="Value bin",
                yaxis_title="Row count",
                paper_bgcolor="#FFFDF8",
                plot_bgcolor="#FFFDF8",
                margin=dict(l=20, r=20, t=45, b=20),
                height=320,
            )
            st.plotly_chart(fig, use_container_width=True)

    dt = col.get("date_range")
    if dt:
        st.subheader("Date range")
        st.write(
            {
                "Earliest": dt["min_date"],
                "Latest": dt["max_date"],
                "Span (days)": dt["span_days"],
                "Valid dates": dt["valid_count"],
                "Unparseable values": dt["invalid_count"],
            }
        )

    cat = col.get("categorical")
    if cat and cat.get("top_values"):
        st.subheader("Category frequencies")
        top_vals = cat["top_values"]
        st.dataframe(top_vals, hide_index=True, width="stretch")
        fig = go.Figure(
            data=[
                go.Bar(
                    x=[item["count"] for item in reversed(top_vals)],
                    y=[item["value"] for item in reversed(top_vals)],
                    orientation="h",
                    marker_color=_SAGE,
                )
            ]
        )
        fig.update_layout(
            title=f"Top values for {col['name']}",
            xaxis_title="Count",
            yaxis_title="Value",
            paper_bgcolor="#FFFDF8",
            plot_bgcolor="#FFFDF8",
            margin=dict(l=20, r=20, t=45, b=20),
            height=max(260, min(520, 40 * len(top_vals) + 80)),
        )
        st.plotly_chart(fig, use_container_width=True)


def _render_snapshot_comparison(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    snapshots: list[ProfilingSnapshotSummary],
) -> None:
    if len(snapshots) < 2:
        st.info("Create at least two profiling snapshots (e.g., across dataset versions or runs) to compare history.")
        return

    snap_map = {
        f"{s.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} · v{s.version_number} ({str(s.id)[:8]})": s.id
        for s in snapshots
    }
    labels = list(snap_map.keys())
    c_left, c_right = st.columns(2)
    baseline_label = c_left.selectbox("Baseline (older)", labels, index=len(labels) - 1, key=f"cmp_base_{dataset_id}")
    current_label = c_right.selectbox("Current (newer)", labels, index=0, key=f"cmp_curr_{dataset_id}")

    try:
        result = call_db(
            compare_profiling_snapshots,
            user,
            dataset_id,
            snap_map[baseline_label],
            snap_map[current_label],
        )
    except (DatabaseUnavailable, PermissionDenied, IngestionError) as exc:
        st.error(str(exc))
        return

    comp = result.comparison
    summary = comp["summary"]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Row count", summary["row_count_after"], delta=summary["row_count_delta"])
    m2.metric("Columns", summary["column_count_after"], delta=summary["column_count_delta"])
    m3.metric("Duplicate rows", summary["duplicate_row_count_after"], delta=summary["duplicate_row_delta"])
    m4.metric("Memory delta", _format_bytes(summary["memory_usage_bytes_delta"], signed=True))

    if comp["added_columns"] or comp["removed_columns"]:
        st.write(
            {
                "Added columns": comp["added_columns"],
                "Removed columns": comp["removed_columns"],
            }
        )

    if comp["type_changes"]:
        st.subheader("Data type changes")
        st.dataframe(comp["type_changes"], hide_index=True, width="stretch")

    if comp["missing_changes"]:
        st.subheader("Missing value changes")
        st.dataframe(comp["missing_changes"], hide_index=True, width="stretch")

    if comp["distribution_changes"]:
        st.subheader("Distribution changes")
        st.dataframe(comp["distribution_changes"], hide_index=True, width="stretch")


def _column_flags(col: dict[str, Any]) -> str:
    flags: list[str] = []
    if col.get("is_empty"):
        flags.append("Empty")
    if col.get("is_constant"):
        flags.append("Constant")
    if col.get("is_high_cardinality"):
        flags.append("High cardinality")
    if col.get("is_mixed"):
        flags.append("Mixed types")
    num = col.get("numeric")
    if num and num.get("has_outliers"):
        flags.append(f"Outliers ({num['outlier_count']})")
    return ", ".join(flags)


def _format_bytes(num_bytes: int, *, signed: bool = False) -> str:
    prefix = "+" if signed and num_bytes > 0 else ("-" if num_bytes < 0 else "")
    val = abs(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024 or unit == "GB":
            return f"{prefix}{val:.1f} {unit}" if unit != "B" else f"{prefix}{int(val)} B"
        val /= 1024.0
    return f"{prefix}{num_bytes} B"
