"""Data Cleaning and Transformation UI: pipeline builder, preview, approval, versions, and history."""

from __future__ import annotations

import uuid
from typing import Any

import streamlit as st

from backend.cleaning.operations import OperationSpec
from backend.database.models import VersionKind
from backend.services.auth_service import AuthenticatedUser
from backend.services.cleaning_service import (
    apply_cleaning,
    download_dataset_version,
    get_cleaning_run,
    list_cleaning_runs,
    preview_cleaning,
)
from backend.services.dataset_service import get_dataset, list_datasets, preview_dataset
from backend.services.errors import CleaningError, IngestionError, PermissionDenied, StorageError
from frontend.ui.db import DatabaseUnavailable, call_db


def render_cleaning(user: AuthenticatedUser) -> None:
    st.title("Data Cleaning")
    st.caption(
        "Configure reproducible transformation pipelines. Original uploaded files are never overwritten; "
        "approved runs create a new cleaned dataset version."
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

    selected_label = st.selectbox("Dataset", labels, index=default_idx, key="cleaning_dataset_select")
    dataset_id = options[selected_label]
    st.session_state["selected_dataset_id"] = str(dataset_id)

    try:
        detail = call_db(get_dataset, user, dataset_id)
        runs = call_db(list_cleaning_runs, user, dataset_id)
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.error(str(exc))
        return

    if not detail.versions:
        st.warning("No versions found for this dataset.")
        return

    tab_build, tab_versions, tab_history = st.tabs(
        ["Build & Apply Pipeline", "Versions & Downloads", "Transformation History"]
    )

    with tab_build:
        _render_pipeline_builder(user, dataset_id, detail, can_write=detail.can_write)

    with tab_versions:
        _render_versions_and_downloads(user, dataset_id, detail)

    with tab_history:
        _render_cleaning_history(user, dataset_id, runs)


def _render_pipeline_builder(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    detail: Any,
    *,
    can_write: bool,
) -> None:
    version_map = {
        f"v{v.version_number} ({v.kind.value}) · {v.row_count if v.row_count is not None else '?'} rows": v
        for v in detail.versions
    }
    ver_labels = list(version_map.keys())
    chosen_ver_label = st.selectbox(
        "Source version",
        ver_labels,
        index=len(ver_labels) - 1,
        key=f"clean_src_ver_{dataset_id}",
    )
    source_ver = version_map[chosen_ver_label]

    try:
        src_preview = call_db(preview_dataset, user, dataset_id, version_id=source_ver.id, limit=5, offset=0)
        col_names = list(src_preview.columns)
    except (DatabaseUnavailable, PermissionDenied, StorageError, IngestionError):
        col_names = [c.name for c in detail.columns]

    if not can_write:
        st.info("You have read-only access to this dataset. Write permission is required to clean data.")
        return

    draft_key = f"cleaning_draft_{dataset_id}"
    preview_key = f"cleaning_preview_{dataset_id}"
    if draft_key not in st.session_state:
        st.session_state[draft_key] = []

    st.subheader("1. Configure cleaning step")
    op_type = st.selectbox(
        "Operation",
        [
            "handle_missing",
            "remove_duplicates",
            "convert_types",
            "clean_strings",
            "standardize_dates",
            "handle_outliers",
        ],
        key=f"clean_op_type_{dataset_id}",
    )

    cfg: dict[str, Any] = {}
    if op_type == "handle_missing":
        strategy = st.selectbox(
            "Missing value strategy",
            ["drop_rows", "drop_columns", "mean", "median", "mode", "constant", "ffill", "bfill"],
            key=f"clean_miss_strat_{dataset_id}",
        )
        cfg["strategy"] = strategy
        if strategy == "drop_rows":
            cfg["columns"] = st.multiselect("Columns (empty = all columns)", col_names, key=f"clean_miss_cols_{dataset_id}")
            cfg["how"] = st.selectbox("Drop row if", ["any", "all"], key=f"clean_miss_how_{dataset_id}")
        elif strategy == "drop_columns":
            cfg["columns"] = st.multiselect("Candidate columns (empty = all)", col_names, key=f"clean_miss_dcols_{dataset_id}")
            cfg["max_missing_pct"] = float(
                st.number_input("Drop columns with missing % >=", 0.0, 100.0, 50.0, 5.0, key=f"clean_miss_pct_{dataset_id}")
            )
        else:
            cfg["columns"] = st.multiselect("Target columns", col_names, key=f"clean_miss_icols_{dataset_id}")
            if strategy == "constant":
                cfg["fill_value"] = st.text_input("Constant fill value", value="0", key=f"clean_miss_const_{dataset_id}")
            elif strategy in {"ffill", "bfill"}:
                lim = st.number_input("Fill limit (0 = unlimited)", 0, 10000, 0, 1, key=f"clean_miss_lim_{dataset_id}")
                if lim > 0:
                    cfg["limit"] = int(lim)

    elif op_type == "remove_duplicates":
        cfg["columns"] = st.multiselect(
            "Key columns (empty = full row duplicates)",
            col_names,
            key=f"clean_dup_cols_{dataset_id}",
        )
        cfg["keep"] = st.selectbox("Occurrence to retain", ["first", "last", "none"], key=f"clean_dup_keep_{dataset_id}")

    elif op_type == "convert_types":
        cfg["columns"] = st.multiselect("Columns to convert", col_names, key=f"clean_type_cols_{dataset_id}")
        c1, c2 = st.columns(2)
        cfg["target_type"] = c1.selectbox(
            "Target type",
            ["numeric", "integer", "float", "datetime", "string"],
            key=f"clean_type_target_{dataset_id}",
        )
        cfg["on_error"] = c2.selectbox("On invalid values", ["coerce", "fail"], key=f"clean_type_err_{dataset_id}")
        if cfg["target_type"] == "datetime":
            dfmt = st.text_input("Optional input date format (e.g. %Y-%m-%d)", key=f"clean_type_dfmt_{dataset_id}")
            if dfmt.strip():
                cfg["date_format"] = dfmt.strip()

    elif op_type == "clean_strings":
        cfg["columns"] = st.multiselect("Text columns", col_names, key=f"clean_str_cols_{dataset_id}")
        s1, s2, s3 = st.columns(3)
        cfg["strip_whitespace"] = s1.checkbox("Trim whitespace", value=True, key=f"clean_str_trim_{dataset_id}")
        cfg["empty_to_null"] = s2.checkbox("Empty strings -> null", value=True, key=f"clean_str_empty_{dataset_id}")
        cfg["standardize_categories"] = s3.checkbox("Collapse internal spaces", value=False, key=f"clean_str_cats_{dataset_id}")
        c_case, c_from, c_to = st.columns(3)
        case_choice = c_case.selectbox("Case normalization", ["none", "lower", "upper", "title"], key=f"clean_str_case_{dataset_id}")
        if case_choice != "none":
            cfg["case_mode"] = case_choice
        rep_from = c_from.text_input("Replace substring (optional)", key=f"clean_str_rfrom_{dataset_id}")
        rep_to = c_to.text_input("Replace with", key=f"clean_str_rto_{dataset_id}")
        if rep_from:
            cfg["replace_from"] = rep_from
            cfg["replace_to"] = rep_to

    elif op_type == "standardize_dates":
        cfg["columns"] = st.multiselect("Date columns", col_names, key=f"clean_dt_cols_{dataset_id}")
        d1, d2, d3 = st.columns(3)
        in_fmt = d1.text_input("Input format (optional)", key=f"clean_dt_in_{dataset_id}")
        cfg["output_format"] = d2.text_input("Output format", value="%Y-%m-%d", key=f"clean_dt_out_{dataset_id}")
        cfg["on_error"] = d3.selectbox("On invalid dates", ["coerce", "fail"], key=f"clean_dt_err_{dataset_id}")
        if in_fmt.strip():
            cfg["input_format"] = in_fmt.strip()

    elif op_type == "handle_outliers":
        cfg["columns"] = st.multiselect("Numeric columns", col_names, key=f"clean_out_cols_{dataset_id}")
        o1, o2, o3 = st.columns(3)
        method = o1.selectbox("Method", ["iqr", "zscore"], key=f"clean_out_method_{dataset_id}")
        cfg["method"] = method
        default_thresh = 1.5 if method == "iqr" else 3.0
        cfg["threshold"] = float(
            o2.number_input("Threshold", 0.1, 20.0, default_thresh, 0.1, key=f"clean_out_thresh_{dataset_id}")
        )
        cfg["action"] = o3.selectbox("Action", ["cap", "remove"], key=f"clean_out_action_{dataset_id}")

    b_add, b_pop, b_clear = st.columns([1, 1, 1])
    if b_add.button("Add step to pipeline", key=f"clean_add_step_{dataset_id}"):
        st.session_state[draft_key].append({"operation_type": op_type, "config": cfg})
        st.session_state.pop(preview_key, None)
        st.rerun()
    if b_pop.button("Remove last step", disabled=not st.session_state[draft_key], key=f"clean_pop_step_{dataset_id}"):
        st.session_state[draft_key].pop()
        st.session_state.pop(preview_key, None)
        st.rerun()
    if b_clear.button("Clear steps", disabled=not st.session_state[draft_key], key=f"clean_clear_steps_{dataset_id}"):
        st.session_state[draft_key] = []
        st.session_state.pop(preview_key, None)
        st.rerun()

    draft_steps: list[dict[str, Any]] = st.session_state[draft_key]
    if not draft_steps:
        st.info("Add one or more cleaning operations above to preview and apply.")
        return

    st.subheader("2. Configured transformation sequence")
    st.dataframe(
        [
            {"Step": idx + 1, "Operation": item["operation_type"], "Parameters": str(item["config"])}
            for idx, item in enumerate(draft_steps)
        ],
        hide_index=True,
        width="stretch",
    )

    specs = [OperationSpec(item["operation_type"], dict(item["config"])) for item in draft_steps]

    if st.button("Preview changes", type="primary", key=f"clean_preview_btn_{dataset_id}"):
        with st.spinner("Simulating cleaning pipeline..."):
            try:
                prev = call_db(preview_cleaning, user, dataset_id, specs, source_version_id=source_ver.id)
            except (DatabaseUnavailable, PermissionDenied, CleaningError, StorageError, IngestionError) as exc:
                st.error(str(exc))
                return
        st.session_state[preview_key] = prev

    prev = st.session_state.get(preview_key)
    if prev is not None:
        st.subheader("3. Before vs after preview")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Rows out", f"{prev.rows_out:,}", delta=prev.rows_out - prev.rows_in)
        m2.metric("Columns out", prev.columns_out, delta=prev.columns_out - prev.columns_in)
        m3.metric("Missing cells", f"{prev.missing_cells_after:,}", delta=prev.missing_cells_after - prev.missing_cells_before)
        m4.metric("Duplicates", prev.duplicate_rows_after, delta=prev.duplicate_rows_after - prev.duplicate_rows_before)
        st.caption(f"Rows removed: {prev.rows_removed:,} | Surviving rows modified: {prev.rows_modified:,}")

        for rep in prev.operation_reports:
            st.write(f"**Step {rep.sequence} (`{rep.operation_type}`):** {rep.summary}")
            for w in rep.warnings:
                st.warning(w)
            if rep.invalid_samples:
                with st.expander(f"Step {rep.sequence} invalid value samples"):
                    st.dataframe(rep.invalid_samples, hide_index=True, width="stretch")

        if prev.preview_rows:
            st.dataframe(prev.preview_rows, hide_index=True, width="stretch")

    st.subheader("4. Explicit approval & execution")
    outlier_removal_checked = True
    has_outlier_remove = any(
        item["operation_type"] == "handle_outliers" and item["config"].get("action") == "remove"
        for item in draft_steps
    )
    if has_outlier_remove:
        st.warning("This pipeline removes statistical outlier rows. Statistical outliers are not always data errors.")
        outlier_removal_checked = st.checkbox(
            "I explicitly approve removing statistical outlier rows.",
            key=f"clean_approve_outliers_{dataset_id}",
        )

    confirmed = st.checkbox(
        "Confirm: create a new cleaned dataset version (original uploaded file will remain unchanged).",
        key=f"clean_confirm_{dataset_id}",
    )

    if st.button(
        "Apply & create cleaned version",
        type="primary",
        disabled=not (confirmed and outlier_removal_checked),
        key=f"clean_apply_btn_{dataset_id}",
    ):
        final_specs: list[OperationSpec] = []
        for item in draft_steps:
            op_cfg = dict(item["config"])
            if item["operation_type"] == "handle_outliers" and op_cfg.get("action") == "remove":
                op_cfg["allow_outlier_removal"] = outlier_removal_checked
            final_specs.append(OperationSpec(item["operation_type"], op_cfg))

        with st.spinner("Applying cleaning pipeline and saving new version..."):
            try:
                run_detail = call_db(
                    apply_cleaning,
                    user,
                    dataset_id,
                    final_specs,
                    approved=confirmed,
                    source_version_id=source_ver.id,
                )
            except (DatabaseUnavailable, PermissionDenied, CleaningError, StorageError, IngestionError) as exc:
                st.error(str(exc))
                return

        st.session_state[draft_key] = []
        st.session_state.pop(preview_key, None)
        st.success(
            f"Created cleaned version v{run_detail.summary.output_version_number} "
            f"({run_detail.summary.rows_out} rows). Original dataset remains preserved."
        )
        st.rerun()


def _render_versions_and_downloads(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    detail: Any,
) -> None:
    st.subheader("Dataset versions")
    st.dataframe(
        [
            {
                "Version": f"v{v.version_number}",
                "Kind": v.kind.value,
                "Rows": v.row_count,
                "Columns": v.column_count,
                "Storage key": v.storage_key,
                "Created": v.created_at.strftime("%Y-%m-%d %H:%M UTC"),
            }
            for v in detail.versions
        ],
        hide_index=True,
        width="stretch",
    )

    ver_map = {f"v{v.version_number} ({v.kind.value})": v for v in detail.versions}
    chosen_label = st.selectbox("Select version to inspect or download", list(ver_map.keys()), key=f"dl_ver_{dataset_id}")
    chosen_ver = ver_map[chosen_label]

    try:
        dl_name, dl_bytes = call_db(download_dataset_version, user, dataset_id, chosen_ver.id)
        st.download_button(
            f"Download v{chosen_ver.version_number} ({'original' if chosen_ver.kind == VersionKind.ORIGINAL else 'cleaned'})",
            data=dl_bytes,
            file_name=dl_name,
            key=f"dl_ver_btn_{chosen_ver.id}",
        )
    except (DatabaseUnavailable, PermissionDenied, StorageError) as exc:
        st.error(str(exc))

    try:
        prev = call_db(preview_dataset, user, dataset_id, version_id=chosen_ver.id, limit=25, offset=0)
        st.dataframe(prev.rows, hide_index=True, width="stretch")
    except (DatabaseUnavailable, PermissionDenied, StorageError, IngestionError) as exc:
        st.error(str(exc))


def _render_cleaning_history(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    runs: list[Any],
) -> None:
    if not runs:
        st.info("No cleaning runs have been recorded for this dataset yet.")
        return

    st.dataframe(
        [
            {
                "Timestamp": r.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "Status": r.status.value,
                "Source": f"v{r.source_version_number}",
                "Output": f"v{r.output_version_number}" if r.output_version_number else "None",
                "Rows in": r.rows_in,
                "Rows out": r.rows_out,
                "Removed": r.rows_removed,
                "Modified": r.rows_modified,
                "Approved": r.approved,
            }
            for r in runs
        ],
        hide_index=True,
        width="stretch",
    )

    run_map = {
        f"{r.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} · {r.status.value} ({str(r.id)[:8]})": r.id
        for r in runs
    }
    chosen_label = st.selectbox("Inspect cleaning run", list(run_map.keys()), key=f"clean_hist_sel_{dataset_id}")
    try:
        run_detail = call_db(get_cleaning_run, user, dataset_id, run_map[chosen_label])
    except (DatabaseUnavailable, PermissionDenied, CleaningError) as exc:
        st.error(str(exc))
        return

    st.dataframe(
        [
            {
                "Seq": op.sequence,
                "Operation": op.operation_type,
                "Status": op.status.value,
                "Rows affected": op.rows_affected,
                "Summary": op.config_json.get("summary", ""),
            }
            for op in run_detail.operations
        ],
        hide_index=True,
        width="stretch",
    )
