"""Pipeline Management & Airflow Orchestration UI."""

from __future__ import annotations

import json
import uuid
from typing import Any

import streamlit as st

from backend.core.config import get_settings
from backend.pipelines.config import DEFAULT_ENABLED_STAGES, VALID_STAGES
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_manage_pipelines
from backend.services.dataset_service import get_dataset, list_datasets
from backend.services.errors import PermissionDenied, PipelineError
from backend.services.pipeline_service import (
    create_pipeline,
    fetch_airflow_task_log,
    get_airflow_health,
    get_pipeline_run,
    list_pipeline_runs,
    list_pipelines,
    retry_pipeline_run,
    sync_pipeline_run_status,
    trigger_pipeline_run,
    update_pipeline,
)
from frontend.ui.db import DatabaseUnavailable, call_db


def render_pipelines(user: AuthenticatedUser) -> None:
    st.title("Pipeline Management")
    st.caption(
        "Configure, schedule, trigger, and monitor Apache Airflow workflows (`data_quality_pipeline`). "
        "Core dataset modules continue working even if Airflow is offline."
    )

    settings = get_settings()
    health = get_airflow_health()
    h1, h2 = st.columns([3, 1])
    if health.available:
        h1.success(f"Airflow status: {health.message} (scheduler={health.scheduler_status}, db={health.metadatabase_status})")
    else:
        h1.warning(f"{health.message} Triggering and live sync are paused until Airflow is started.")
    h2.link_button("Open Airflow UI", settings.airflow_base_url)

    can_manage = user_can_manage_pipelines(user)
    try:
        pipelines = call_db(list_pipelines, user)
        runs = call_db(list_pipeline_runs, user, limit=50)
        datasets, _total = call_db(list_datasets, user, limit=200, offset=0)
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return

    tab_list, tab_create, tab_history = st.tabs(
        ["Pipelines & Trigger", "Create Pipeline", "Execution History & Tasks"]
    )

    with tab_list:
        _render_pipelines_tab(user, pipelines, datasets, can_manage=can_manage)

    with tab_create:
        _render_create_tab(user, datasets, can_manage=can_manage)

    with tab_history:
        _render_history_tab(user, runs, can_manage=can_manage)


def _render_pipelines_tab(
    user: AuthenticatedUser,
    pipelines: list[Any],
    datasets: list[Any],
    *,
    can_manage: bool,
) -> None:
    if not pipelines:
        st.info("No pipelines visible. Engineers or administrators can create one in 'Create Pipeline'.")
        return

    ds_name_map = {ds.id: ds.name for ds in datasets}
    st.dataframe(
        [
            {
                "Name": p.name,
                "Dataset": ds_name_map.get(p.dataset_id, "Any (System)" if p.dataset_id is None else str(p.dataset_id)[:8]),
                "Schedule": p.schedule or "Manual",
                "Active": p.is_active,
                "Paused": p.is_paused,
                "Stages": ", ".join(p.config_json.get("enabled_stages", [])) or "Default",
                "Retries": p.config_json.get("retries", 1),
            }
            for p in pipelines
        ],
        hide_index=True,
        width="stretch",
    )

    pipe_map = {f"{p.name} ({str(p.id)[:8]})": p for p in pipelines}
    selected_pipe = pipe_map[st.selectbox("Select pipeline", list(pipe_map.keys()), key="pipe_select")]

    st.write(
        {
            "Pipeline ID": str(selected_pipe.id),
            "Description": selected_pipe.description,
            "Schedule": selected_pipe.schedule or "Manual only",
            "Active": selected_pipe.is_active,
            "Paused": selected_pipe.is_paused,
            "Configuration": selected_pipe.config_json,
        }
    )

    if not can_manage:
        st.info("Data analysts have read-only pipeline visibility. Contact an engineer or admin to trigger or edit pipelines.")
        return

    trigger_ds_id = selected_pipe.dataset_id
    trigger_ver_id: uuid.UUID | None = None
    if trigger_ds_id is None:
        if not datasets:
            st.warning("Upload a dataset first to trigger the system pipeline.")
            return
        ds_opts = {f"{d.name} ({d.original_filename})": d.id for d in datasets}
        trigger_ds_id = ds_opts[st.selectbox("Target dataset", list(ds_opts.keys()), key="sys_pipe_ds")]

    try:
        ds_detail = call_db(get_dataset, user, trigger_ds_id)
        if ds_detail.versions:
            ver_opts = {"Latest version": None}
            for v in ds_detail.versions:
                ver_opts[f"v{v.version_number} ({v.kind.value})"] = v.id
            trigger_ver_id = ver_opts[st.selectbox("Dataset version", list(ver_opts.keys()), key="trig_ver")]
    except (DatabaseUnavailable, PermissionDenied):
        pass

    c1, c2, c3 = st.columns(3)
    if c1.button("Trigger pipeline", type="primary", key=f"trig_btn_{selected_pipe.id}"):
        with st.spinner("Submitting DAG run to Apache Airflow..."):
            try:
                summary = call_db(
                    trigger_pipeline_run,
                    user,
                    selected_pipe.id,
                    dataset_id=trigger_ds_id,
                    version_id=trigger_ver_id,
                )
            except (DatabaseUnavailable, PermissionDenied, PipelineError) as exc:
                st.error(str(exc))
                return
        st.session_state["selected_pipeline_run_id"] = str(summary.id)
        st.success(f"Queued run {str(summary.id)[:8]} (Airflow DAG run: {summary.airflow_dag_run_id}).")
        st.rerun()

    pause_label = "Resume pipeline" if selected_pipe.is_paused else "Pause pipeline"
    if c2.button(pause_label, key=f"pause_btn_{selected_pipe.id}"):
        try:
            call_db(update_pipeline, user, selected_pipe.id, is_paused=not selected_pipe.is_paused)
        except (DatabaseUnavailable, PermissionDenied, PipelineError) as exc:
            st.error(str(exc))
            return
        st.rerun()

    enable_label = "Disable pipeline" if selected_pipe.is_active else "Enable pipeline"
    if c3.button(enable_label, key=f"active_btn_{selected_pipe.id}"):
        try:
            call_db(update_pipeline, user, selected_pipe.id, is_active=not selected_pipe.is_active)
        except (DatabaseUnavailable, PermissionDenied, PipelineError) as exc:
            st.error(str(exc))
            return
        st.rerun()


def _render_create_tab(user: AuthenticatedUser, datasets: list[Any], *, can_manage: bool) -> None:
    if not can_manage:
        st.info("Only administrators and data engineers can create or configure pipelines.")
        return
    if not datasets:
        st.info("Upload a dataset first before creating a dataset pipeline.")
        return

    name = st.text_input("Pipeline name", key="new_pipe_name", placeholder="Daily Orders Quality & Anomaly Check")
    desc = st.text_area("Description", key="new_pipe_desc", placeholder="Profiles, validates, and monitors anomalies.")

    ds_map = {f"{d.name} ({d.original_filename}) — {str(d.id)[:8]}": d.id for d in datasets}
    ds_id = ds_map[st.selectbox("Dataset", list(ds_map.keys()), key="new_pipe_ds")]

    ver_id_str: str | None = None
    try:
        ds_detail = call_db(get_dataset, user, ds_id)
        if ds_detail.versions:
            ver_map = {"Latest version (auto)": None}
            for v in ds_detail.versions:
                ver_map[f"v{v.version_number} ({v.kind.value})"] = str(v.id)
            ver_id_str = ver_map[st.selectbox("Target version", list(ver_map.keys()), key="new_pipe_ver")]
    except (DatabaseUnavailable, PermissionDenied):
        pass

    stages = st.multiselect(
        "Enabled processing stages",
        list(VALID_STAGES),
        default=list(DEFAULT_ENABLED_STAGES),
        key="new_pipe_stages",
    )

    cleaning_ops_txt = "[]"
    if "cleaning" in stages:
        cleaning_ops_txt = st.text_area(
            "Cleaning operations JSON (optional list)",
            value='[{"operation_type": "remove_duplicates", "config": {"keep": "first"}}]',
            key="new_pipe_clean_ops",
        )

    s1, s2 = st.columns(2)
    sched_mode = s1.selectbox("Schedule", ["Manual only", "@hourly", "@daily", "@weekly", "@monthly", "Custom cron"], key="new_pipe_sched_mode")
    custom_cron = s2.text_input("Custom 5-field cron (if selected)", value="0 6 * * *", key="new_pipe_cron")
    schedule = None if sched_mode == "Manual only" else (custom_cron if sched_mode == "Custom cron" else sched_mode)

    r1, r2, r3 = st.columns(3)
    retries = int(r1.number_input("Retries", 0, 10, 1, 1, key="new_pipe_retries"))
    retry_delay = int(r2.number_input("Retry delay (sec)", 5, 3600, 30, 5, key="new_pipe_rdelay"))
    timeout_sec = int(r3.number_input("Timeout (sec)", 30, 7200, 600, 30, key="new_pipe_timeout"))

    n1, n2, n3 = st.columns(3)
    notify_fail = n1.checkbox("Notify on failure", value=True, key="new_pipe_nfail")
    notify_ok = n2.checkbox("Notify on success", value=False, key="new_pipe_nok")
    allow_conc = n3.checkbox("Allow overlapping runs", value=False, key="new_pipe_conc")

    if st.button("Create pipeline", type="primary", key="create_pipe_btn"):
        try:
            cleaning_ops = json.loads(cleaning_ops_txt or "[]")
            created = call_db(
                create_pipeline,
                user,
                name=name,
                description=desc,
                dataset_id=ds_id,
                schedule=schedule,
                config={
                    "version_id": ver_id_str,
                    "enabled_stages": stages,
                    "cleaning_operations": cleaning_ops,
                    "retries": retries,
                    "retry_delay_seconds": retry_delay,
                    "execution_timeout_seconds": timeout_sec,
                    "notify_on_failure": notify_fail,
                    "notify_on_success": notify_ok,
                    "allow_concurrent_runs": allow_conc,
                },
            )
        except (ValueError, DatabaseUnavailable, PermissionDenied, PipelineError) as exc:
            st.error(str(exc))
            return
        st.success(f"Created pipeline '{created.name}' ({str(created.id)[:8]}).")
        st.rerun()


def _render_history_tab(user: AuthenticatedUser, runs: list[Any], *, can_manage: bool) -> None:
    if not runs:
        st.info("No pipeline executions recorded yet.")
        return

    st.dataframe(
        [
            {
                "Run ID": str(r.id)[:8],
                "Pipeline": r.pipeline_name,
                "Status": r.business_status.value,
                "Airflow Run": r.airflow_dag_run_id or "—",
                "Started": r.started_at.strftime("%Y-%m-%d %H:%M:%S UTC") if r.started_at else "Queued",
                "Duration (s)": r.duration_seconds,
                "Error": (r.error_message or "")[:80],
            }
            for r in runs
        ],
        hide_index=True,
        width="stretch",
    )

    run_map = {
        f"{r.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} · {r.pipeline_name} · {r.business_status.value} ({str(r.id)[:8]})": r
        for r in runs
    }
    labels = list(run_map.keys())
    default_idx = 0
    remembered = st.session_state.get("selected_pipeline_run_id")
    if remembered:
        for idx, r in enumerate(run_map.values()):
            if str(r.id) == str(remembered):
                default_idx = idx
                break

    chosen_run = run_map[st.selectbox("Inspect run", labels, index=default_idx, key="pipe_run_sel")]
    st.session_state["selected_pipeline_run_id"] = str(chosen_run.id)

    b1, b2 = st.columns(2)
    if b1.button("Sync status from Airflow", key=f"sync_run_{chosen_run.id}"):
        try:
            call_db(sync_pipeline_run_status, user, chosen_run.id)
        except (DatabaseUnavailable, PermissionDenied, PipelineError) as exc:
            st.error(str(exc))
        else:
            st.rerun()

    if can_manage and b2.button("Retry / rerun pipeline", key=f"retry_run_{chosen_run.id}"):
        try:
            new_run = call_db(retry_pipeline_run, user, chosen_run.id)
        except (DatabaseUnavailable, PermissionDenied, PipelineError) as exc:
            st.error(str(exc))
            return
        st.session_state["selected_pipeline_run_id"] = str(new_run.id)
        st.success(f"Triggered rerun {str(new_run.id)[:8]}.")
        st.rerun()

    try:
        detail = call_db(get_pipeline_run, user, chosen_run.id)
    except (DatabaseUnavailable, PermissionDenied, PipelineError) as exc:
        st.error(str(exc))
        return

    if detail.summary.error_message:
        st.error(f"Run error: {detail.summary.error_message}")

    if detail.summary.summary_json:
        with st.expander("Output references & summary"):
            st.write(detail.summary.summary_json)

    st.subheader("Task execution status")
    if detail.tasks:
        st.dataframe(
            [
                {
                    "Task": t.task_id,
                    "Status": t.status.value,
                    "Try": t.try_number,
                    "Duration (s)": t.duration_seconds,
                    "Error": t.error_message or "",
                }
                for t in detail.tasks
            ],
            hide_index=True,
            width="stretch",
        )
        task_choices = [t.task_id for t in detail.tasks]
        sel_task = st.selectbox("Fetch Airflow task log", task_choices, key=f"log_task_{chosen_run.id}")
        if st.button("Load Airflow log", key=f"load_log_{chosen_run.id}"):
            try:
                log_text = call_db(fetch_airflow_task_log, user, chosen_run.id, sel_task)
            except (DatabaseUnavailable, PermissionDenied, PipelineError) as exc:
                st.warning(str(exc))
            else:
                st.code(log_text[-4000:], language="text")
    else:
        st.info("No task executions recorded yet for this run.")

    if detail.logs:
        st.subheader("Application pipeline logs")
        st.dataframe(
            [
                {
                    "Time": lg.created_at.strftime("%H:%M:%S UTC"),
                    "Level": lg.level.value.upper(),
                    "Message": lg.message,
                }
                for lg in detail.logs
            ],
            hide_index=True,
            width="stretch",
        )

