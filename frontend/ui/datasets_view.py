"""Dataset registration, management, schema inspection, raw preview, download, and access control."""

from __future__ import annotations

import math
import uuid

import streamlit as st

from backend.core.config import get_settings
from backend.database.models import AccessPermission, DatasetFormat
from backend.ingestion.readers import list_excel_sheets
from backend.services.auth_service import AuthenticatedUser
from backend.services.dataset_service import (
    download_dataset_bytes,
    get_dataset,
    grant_dataset_access,
    list_dataset_access,
    list_datasets,
    list_shareable_users,
    preview_dataset,
    revoke_dataset_access,
    upload_dataset,
)
from backend.services.errors import IngestionError, PermissionDenied, StorageError
from frontend.ui.db import DatabaseUnavailable, call_db


def render_datasets(user: AuthenticatedUser) -> None:
    st.title("Datasets")
    st.caption("Browse accessible datasets, inspect schemas, or register a new dataset.")

    tab_browse, tab_upload = st.tabs(["Browse & Manage", "Upload Dataset"])
    with tab_browse:
        _render_browse_manage_tab(user)
    with tab_upload:
        _render_upload_tab(user)


def _render_browse_manage_tab(user: AuthenticatedUser) -> None:

    col_search, col_fmt, col_size = st.columns([3, 1, 1])
    search = col_search.text_input(
        "Search by name or filename",
        key="datasets_search",
        placeholder="Filter datasets...",
    )
    fmt_choice = col_fmt.selectbox(
        "Format",
        ["All", "csv", "xlsx", "json"],
        key="datasets_format",
    )
    page_size = col_size.selectbox("Per page", [10, 25, 50], index=0, key="datasets_page_size")
    selected_fmt = None if fmt_choice == "All" else DatasetFormat(fmt_choice)

    page_num = int(st.session_state.get("datasets_page_num", 1))
    offset = max(0, (page_num - 1) * int(page_size))

    try:
        items, total = call_db(
            list_datasets,
            user,
            search=search or None,
            file_format=selected_fmt,
            limit=int(page_size),
            offset=offset,
        )
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return

    if total == 0:
        st.info("No datasets match your filters. Use the Upload Dataset tab to register your first dataset.")
        return

    total_pages = max(1, math.ceil(total / int(page_size)))
    if page_num > total_pages:
        st.session_state["datasets_page_num"] = 1
        st.rerun()

    st.dataframe(
        [
            {
                "Name": item.name,
                "Original file": item.original_filename,
                "Format": item.file_format.value.upper(),
                "Rows": item.row_count,
                "Columns": item.column_count,
                "Size (B)": item.file_size_bytes,
                "Status": item.status.value,
                "Owner": item.owner_username,
                "Uploaded": item.created_at.strftime("%Y-%m-%d %H:%M UTC"),
                "Dataset ID": str(item.id),
            }
            for item in items
        ],
        hide_index=True,
        width="stretch",
    )

    if total_pages > 1:
        p_col1, p_col2 = st.columns([1, 4])
        new_page = p_col1.number_input(
            "Page",
            min_value=1,
            max_value=total_pages,
            value=page_num,
            step=1,
            key="datasets_page_input",
        )
        if int(new_page) != page_num:
            st.session_state["datasets_page_num"] = int(new_page)
            st.rerun()
        p_col2.caption(f"Showing page {page_num} of {total_pages} ({total} total datasets)")

    options = {f"{item.name} ({item.original_filename}) — {str(item.id)[:8]}": item.id for item in items}
    option_labels = list(options.keys())
    default_index = 0
    remembered = st.session_state.get("selected_dataset_id")
    if remembered:
        for idx, ds_id in enumerate(options.values()):
            if str(ds_id) == str(remembered):
                default_index = idx
                break

    selected_label = st.selectbox(
        "Inspect dataset",
        option_labels,
        index=default_index,
        key="datasets_selected_label",
    )
    selected_id = options[selected_label]
    st.session_state["selected_dataset_id"] = str(selected_id)

    _render_dataset_detail(user, selected_id)


def _render_upload_tab(user: AuthenticatedUser) -> None:
    settings = get_settings()
    st.subheader("Upload Dataset")
    st.caption(
        f"Supported formats: CSV, XLSX, and JSON (up to {settings.max_upload_size_mb} MB). "
        "Original files are preserved unchanged outside PostgreSQL."
    )

    uploaded = st.file_uploader(
        "Choose a dataset file",
        type=["csv", "xlsx", "json"],
        key="upload_file_widget",
    )
    dataset_name = st.text_input(
        "Dataset name (optional)",
        key="upload_dataset_name",
        placeholder="Defaults to the uploaded filename",
    )

    if uploaded is None:
        st.info("Select a .csv, .xlsx, or .json file to validate and register.")
        return

    raw_bytes = uploaded.getvalue()
    selected_sheet: str | None = None
    if uploaded.name.lower().endswith(".xlsx"):
        try:
            sheets = list_excel_sheets(raw_bytes)
        except IngestionError as exc:
            st.error(str(exc))
            return
        if len(sheets) > 1:
            selected_sheet = st.selectbox(
                "Excel worksheet",
                options=sheets,
                key="upload_excel_sheet",
                help="Select which worksheet to register for this dataset version.",
            )
        else:
            selected_sheet = sheets[0]
            st.caption(f"Worksheet detected: `{selected_sheet}`")

    if st.button("Register dataset", type="primary", key="upload_submit_btn"):
        with st.spinner("Validating file and storing dataset..."):
            try:
                summary = call_db(
                    upload_dataset,
                    user,
                    filename=uploaded.name,
                    data=raw_bytes,
                    dataset_name=dataset_name or None,
                    content_type=uploaded.type,
                    sheet_name=selected_sheet,
                )
            except (DatabaseUnavailable, IngestionError, StorageError, PermissionDenied) as exc:
                st.error(str(exc))
                return

        st.session_state["selected_dataset_id"] = str(summary.id)
        st.success(f"Registered '{summary.name}' ({summary.id}).")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Rows", summary.row_count if summary.row_count is not None else "—")
        c2.metric("Columns", summary.column_count if summary.column_count is not None else "—")
        c3.metric("Format", summary.file_format.value.upper())
        c4.metric("Size", f"{summary.file_size_bytes:,} B")
        st.write(
            {
                "Dataset ID": str(summary.id),
                "Original filename": summary.original_filename,
                "Storage backend": summary.storage_backend.value,
                "Storage key": summary.storage_key,
                "Content SHA-256": summary.content_hash,
                "Schema fingerprint": summary.schema_fingerprint,
            }
        )


def _render_dataset_detail(user: AuthenticatedUser, dataset_id: uuid.UUID) -> None:
    try:
        detail = call_db(get_dataset, user, dataset_id)
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.error(str(exc))
        return

    summary = detail.summary
    st.divider()
    st.subheader(summary.name)

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Rows", summary.row_count if summary.row_count is not None else "—")
    m2.metric("Columns", summary.column_count if summary.column_count is not None else "—")
    m3.metric("Format", summary.file_format.value.upper())
    m4.metric("Access", "Read / Write" if detail.can_write else "Read only")

    with st.expander("Metadata and storage details", expanded=True):
        st.write(
            {
                "Dataset ID": str(summary.id),
                "Original filename": summary.original_filename,
                "Owner": summary.owner_username,
                "Status": summary.status.value,
                "File size (bytes)": summary.file_size_bytes,
                "Storage backend": summary.storage_backend.value,
                "Storage key": summary.storage_key,
                "Content SHA-256": summary.content_hash,
                "Schema fingerprint": summary.schema_fingerprint,
                "Versions": len(detail.versions),
            }
        )

    try:
        dl_filename, dl_bytes = call_db(download_dataset_bytes, user, dataset_id)
        st.download_button(
            "Download original file",
            data=dl_bytes,
            file_name=dl_filename,
            key=f"download_original_{dataset_id}",
        )
    except (DatabaseUnavailable, PermissionDenied, StorageError) as exc:
        st.warning(f"Original file download unavailable: {exc}")

    st.subheader("Registered schema")
    if detail.columns:
        st.dataframe(
            [
                {
                    "Position": col.position + 1,
                    "Column": col.name,
                    "Inferred type": col.inferred_type,
                }
                for col in detail.columns
            ],
            hide_index=True,
            width="stretch",
        )
    else:
        st.info("No column metadata is registered for this dataset.")

    st.subheader("Data preview")
    prev_col1, prev_col2 = st.columns([1, 1])
    preview_limit = prev_col1.selectbox("Rows per preview page", [25, 50, 100], index=0, key=f"prev_limit_{dataset_id}")
    total_rows = summary.row_count or 0
    max_preview_pages = max(1, math.ceil(total_rows / int(preview_limit)))
    preview_page = prev_col2.number_input(
        "Preview page",
        min_value=1,
        max_value=max_preview_pages,
        value=1,
        step=1,
        key=f"prev_page_{dataset_id}",
    )
    preview_offset = (int(preview_page) - 1) * int(preview_limit)

    try:
        preview = call_db(
            preview_dataset,
            user,
            dataset_id,
            limit=int(preview_limit),
            offset=preview_offset,
        )
        st.caption(
            f"Showing rows {preview.offset + 1}–{min(preview.offset + len(preview.rows), preview.total_rows)} "
            f"of {preview.total_rows:,}."
        )
        st.dataframe(preview.rows, hide_index=True, width="stretch")
    except (DatabaseUnavailable, PermissionDenied, StorageError, IngestionError) as exc:
        st.error(str(exc))

    if detail.can_manage_access:
        _render_access_management(user, dataset_id)


def _render_access_management(user: AuthenticatedUser, dataset_id: uuid.UUID) -> None:
    st.subheader("Sharing and permissions")
    try:
        grants = call_db(list_dataset_access, user, dataset_id)
        shareable = call_db(list_shareable_users, user, dataset_id)
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.error(str(exc))
        return

    if grants:
        st.dataframe(
            [
                {
                    "Username": g.username,
                    "Email": g.email,
                    "Name": g.full_name,
                    "Permission": g.permission.value,
                    "Granted": g.created_at.strftime("%Y-%m-%d %H:%M UTC"),
                }
                for g in grants
            ],
            hide_index=True,
            width="stretch",
        )
    else:
        st.caption("No additional users have been granted access to this dataset.")

    if not shareable:
        st.info("No other active users are available to share with.")
        return

    user_map = {f"{u.username} ({u.email})": u for u in shareable}
    g_col1, g_col2, g_col3 = st.columns([3, 1, 1])
    chosen_label = g_col1.selectbox("User", list(user_map.keys()), key=f"share_user_{dataset_id}")
    chosen_perm = g_col2.selectbox("Permission", ["read", "write"], key=f"share_perm_{dataset_id}")
    if g_col3.button("Grant access", key=f"grant_btn_{dataset_id}", type="primary"):
        target = user_map[chosen_label]
        try:
            call_db(
                grant_dataset_access,
                user,
                dataset_id,
                target_user_id=target.id,
                permission=AccessPermission(chosen_perm),
            )
        except (DatabaseUnavailable, PermissionDenied, IngestionError) as exc:
            st.error(str(exc))
            return
        st.success(f"Granted {chosen_perm} access to {target.username}.")
        st.rerun()

    if grants:
        grant_map = {f"{g.username} ({g.permission.value})": g for g in grants}
        r_col1, r_col2 = st.columns([3, 1])
        revoke_label = r_col1.selectbox("Revoke user", list(grant_map.keys()), key=f"revoke_user_{dataset_id}")
        if r_col2.button("Revoke access", key=f"revoke_btn_{dataset_id}"):
            target_grant = grant_map[revoke_label]
            try:
                call_db(revoke_dataset_access, user, dataset_id, target_user_id=target_grant.user_id)
            except (DatabaseUnavailable, PermissionDenied) as exc:
                st.error(str(exc))
                return
            st.success(f"Revoked access for {target_grant.username}.")
            st.rerun()
