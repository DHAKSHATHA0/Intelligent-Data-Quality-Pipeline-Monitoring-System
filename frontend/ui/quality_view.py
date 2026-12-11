"""Data Quality Engine UI: rule configuration, validation runs, scores, and history."""

from __future__ import annotations

import uuid
from typing import Any

import plotly.graph_objects as go
import streamlit as st

from backend.database.models import QualityDimension, RuleSeverity
from backend.quality.rules import COLUMN_REQUIRED_RULE_TYPES, RULE_TYPE_DIMENSIONS, VALID_COMPARISON_OPS, VALID_EXPECTED_TYPES
from backend.services.auth_service import AuthenticatedUser
from backend.services.dataset_service import get_dataset, list_datasets
from backend.services.errors import IngestionError, PermissionDenied, QualityError, StorageError
from backend.services.quality_service import (
    ValidationRunSummary,
    compare_validation_history,
    create_validation_rule,
    delete_validation_rule,
    generate_starter_rules,
    get_validation_run,
    list_validation_rules,
    list_validation_runs,
    run_validation,
    update_validation_rule,
)
from frontend.ui.db import DatabaseUnavailable, call_db

_FOREST = "#1B4332"
_SAGE = "#52B788"
_AMBER = "#D97706"
_CRIMSON = "#B91C1C"


def render_quality(user: AuthenticatedUser) -> None:
    st.title("Data Quality")
    st.caption(
        "Configure validation rules, evaluate datasets with Great Expectations and custom checks, "
        "and inspect explainable weighted quality scores."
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

    selected_label = st.selectbox("Dataset", labels, index=default_idx, key="quality_dataset_select")
    dataset_id = options[selected_label]
    st.session_state["selected_dataset_id"] = str(dataset_id)

    try:
        detail = call_db(get_dataset, user, dataset_id)
        rules = call_db(list_validation_rules, user, dataset_id)
        runs = call_db(list_validation_runs, user, dataset_id)
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.error(str(exc))
        return

    col_names = [col.name for col in detail.columns]

    c_engine, c_btn, c_info = st.columns([2, 1, 3])
    engine_choice = c_engine.selectbox(
        "Validation engine",
        ["Auto (GX + Custom)", "Custom Python"],
        key=f"quality_engine_{dataset_id}",
    )
    engine_mode = "auto" if engine_choice.startswith("Auto") else "custom"

    if c_btn.button(
        "Run validation",
        type="primary",
        disabled=not detail.can_write,
        key=f"run_validation_btn_{dataset_id}",
    ):
        with st.spinner("Running validation checks..."):
            try:
                created_run = call_db(run_validation, user, dataset_id, engine_mode=engine_mode)
            except (DatabaseUnavailable, PermissionDenied, QualityError, IngestionError, StorageError) as exc:
                st.error(str(exc))
                return
        st.session_state["selected_validation_run_id"] = str(created_run.summary.id)
        st.success("Validation run completed.")
        st.rerun()

    if not detail.can_write:
        c_info.caption("Read-only access: you can view reports and history, but cannot edit rules or run validation.")
    else:
        c_info.caption(f"Configured rules: {len(rules)} ({sum(1 for r in rules if r.enabled)} enabled) | Runs: {len(runs)}")

    tab_report, tab_rules, tab_history = st.tabs(["Quality Report", "Validation Rules", "History & Compare"])

    with tab_report:
        _render_quality_report(user, dataset_id, runs)

    with tab_rules:
        _render_rules_manager(user, dataset_id, col_names, rules, can_write=detail.can_write)

    with tab_history:
        _render_history_and_compare(user, dataset_id, runs)


def _render_quality_report(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    runs: list[ValidationRunSummary],
) -> None:
    if not runs:
        st.info(
            "No validation runs exist for this dataset yet. "
            "Configure rules (or generate starter rules) in the Validation Rules tab, then click 'Run validation'."
        )
        return

    run_map = {
        f"{r.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} · v{r.version_number} · "
        f"{f'{r.quality_score:.2f}%' if r.quality_score is not None else 'Not scored'} ({str(r.id)[:8]})": r
        for r in runs
    }
    labels = list(run_map.keys())
    default_idx = 0
    remembered = st.session_state.get("selected_validation_run_id")
    if remembered:
        for idx, run in enumerate(run_map.values()):
            if str(run.id) == str(remembered):
                default_idx = idx
                break

    chosen_label = st.selectbox("Validation run", labels, index=default_idx, key=f"val_run_select_{dataset_id}")
    chosen_run = run_map[chosen_label]
    st.session_state["selected_validation_run_id"] = str(chosen_run.id)

    try:
        run_detail = call_db(get_validation_run, user, dataset_id, chosen_run.id)
    except (DatabaseUnavailable, PermissionDenied, QualityError) as exc:
        st.error(str(exc))
        return

    s = run_detail.summary
    score_str = f"{s.quality_score:.2f}%" if s.quality_score is not None else "Not scored"

    if s.has_critical_failure:
        st.error("Critical failure present: one or more critical rules failed or the dataset is empty.")
    elif s.quality_score is not None and s.warning_count == 0 and s.failed_count == 0:
        st.success("All evaluated rules passed with no critical failures or warnings.")

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("Quality score", score_str)
    m2.metric("Passed", s.passed_count)
    m3.metric("Failed", s.failed_count)
    m4.metric("Warnings", s.warning_count)
    m5.metric("Skipped", s.skipped_count)
    m6.metric("Unavailable", s.unavailable_count)

    dim_scores = s.summary_json.get("dimension_scores", {})
    if dim_scores:
        dims = list(dim_scores.keys())
        scores = [dim_scores[d]["score"] if dim_scores[d]["score"] is not None else 0.0 for d in dims]
        colors = [
            _CRIMSON if dim_scores[d]["failed"] > 0 else (_AMBER if dim_scores[d]["warning"] > 0 else _SAGE)
            for d in dims
        ]
        fig = go.Figure(
            data=[
                go.Bar(
                    x=[d.title() for d in dims],
                    y=scores,
                    marker_color=colors,
                    text=[f"{dim_scores[d]['score']:.1f}%" if dim_scores[d]["score"] is not None else "N/A" for d in dims],
                    textposition="auto",
                )
            ]
        )
        fig.update_layout(
            title="Score by quality dimension",
            xaxis_title="Dimension",
            yaxis_title="Score (%)",
            yaxis_range=[0, 105],
            paper_bgcolor="#FFFDF8",
            plot_bgcolor="#FFFDF8",
            margin=dict(l=20, r=20, t=45, b=20),
            height=320,
        )
        st.plotly_chart(fig, use_container_width=True)

    breakdown = s.summary_json.get("explainable_breakdown", {})
    if breakdown:
        with st.expander("Explainable score calculation"):
            st.caption(breakdown.get("note", ""))
            st.write(
                {
                    "Formula": breakdown.get("formula"),
                    "Credits": breakdown.get("credits"),
                    "Weighted credit sum": breakdown.get("weighted_credit_sum"),
                    "Applicable weight sum": breakdown.get("applicable_weight_sum"),
                }
            )
            if breakdown.get("rule_contributions"):
                st.dataframe(breakdown["rule_contributions"], hide_index=True, width="stretch")

    st.subheader("Rule results")
    if not run_detail.results:
        st.info("No rules were present during this validation run.")
        return

    st.dataframe(
        [
            {
                "Rule": res.rule_name,
                "Dimension": res.dimension.value,
                "Severity": res.severity.value,
                "Weight": res.weight,
                "Status": res.status.value,
                "Failed rows": res.failed_row_count,
                "Engine": res.details_json.get("engine", "custom_python"),
            }
            for res in run_detail.results
        ],
        hide_index=True,
        width="stretch",
    )

    failing_with_samples = [
        res for res in run_detail.results if res.details_json.get("failed_samples")
    ]
    if failing_with_samples:
        st.subheader("Failed-row samples")
        for res in failing_with_samples:
            with st.expander(f"{res.rule_name} ({res.failed_row_count} failing rows — showing sample)"):
                samples = res.details_json["failed_samples"]
                rows = [{"row_index": item["row_index"], **item["values"]} for item in samples]
                st.dataframe(rows, hide_index=True, width="stretch")


def _render_rules_manager(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    col_names: list[str],
    rules: list[Any],
    *,
    can_write: bool,
) -> None:
    if can_write:
        if st.button("Generate starter rules from schema", key=f"starter_rules_{dataset_id}"):
            try:
                call_db(generate_starter_rules, user, dataset_id)
            except (DatabaseUnavailable, PermissionDenied, QualityError) as exc:
                st.error(str(exc))
                return
            st.success("Starter rules generated.")
            st.rerun()

    if rules:
        st.dataframe(
            [
                {
                    "Name": r.name,
                    "Dimension": r.dimension.value,
                    "Rule type": r.rule_type,
                    "Column": r.column_name or "Dataset-wide",
                    "Severity": r.severity.value,
                    "Weight": r.weight,
                    "Enabled": r.enabled,
                }
                for r in rules
            ],
            hide_index=True,
            width="stretch",
        )
    else:
        st.info("No validation rules configured yet. Generate starter rules or create one below.")

    if not can_write:
        return

    if rules:
        st.subheader("Edit or toggle existing rule")
        rule_map = {f"{r.name} ({r.rule_type}) — {str(r.id)[:6]}": r for r in rules}
        chosen_rule_label = st.selectbox("Select rule", list(rule_map.keys()), key=f"edit_rule_sel_{dataset_id}")
        target_rule = rule_map[chosen_rule_label]

        e1, e2, e3 = st.columns([1, 1, 1])
        sev_options = [s.value for s in RuleSeverity]
        new_sev = e1.selectbox(
            "Severity",
            sev_options,
            index=sev_options.index(target_rule.severity.value),
            key=f"edit_sev_{target_rule.id}",
        )
        new_weight = e2.number_input(
            "Weight",
            min_value=0.5,
            max_value=100.0,
            value=float(target_rule.weight),
            step=1.0,
            key=f"edit_weight_{target_rule.id}",
        )
        new_enabled = e3.checkbox("Enabled", value=target_rule.enabled, key=f"edit_enabled_{target_rule.id}")

        b1, b2 = st.columns([1, 1])
        if b1.button("Save rule changes", key=f"save_rule_btn_{target_rule.id}", type="primary"):
            try:
                call_db(
                    update_validation_rule,
                    user,
                    dataset_id,
                    target_rule.id,
                    severity=RuleSeverity(new_sev),
                    weight=float(new_weight),
                    enabled=new_enabled,
                )
            except (DatabaseUnavailable, PermissionDenied, QualityError) as exc:
                st.error(str(exc))
                return
            st.success("Rule updated.")
            st.rerun()

        if b2.button("Delete rule", key=f"delete_rule_btn_{target_rule.id}"):
            try:
                call_db(delete_validation_rule, user, dataset_id, target_rule.id)
            except (DatabaseUnavailable, PermissionDenied, QualityError) as exc:
                st.error(str(exc))
                return
            st.success("Rule deleted.")
            st.rerun()

    st.subheader("Add validation rule")
    rule_types = list(RULE_TYPE_DIMENSIONS.keys())
    selected_type = st.selectbox("Rule type", rule_types, key=f"new_rule_type_{dataset_id}")
    dimension = RULE_TYPE_DIMENSIONS[selected_type]
    st.caption(f"Quality dimension: **{dimension.value}**")

    target_col: str | None = None
    if selected_type in COLUMN_REQUIRED_RULE_TYPES:
        if col_names:
            target_col = st.selectbox("Target column", col_names, key=f"new_rule_col_{dataset_id}")
        else:
            target_col = st.text_input("Target column", key=f"new_rule_col_text_{dataset_id}")

    cfg: dict[str, Any] = {}
    if selected_type == "not_null":
        cfg["max_null_pct"] = st.number_input("Max allowed null %", 0.0, 100.0, 0.0, 0.5, key=f"cfg_null_{dataset_id}")
    elif selected_type == "min_row_count":
        cfg["min_rows"] = int(st.number_input("Minimum row count", 0, 10_000_000, 1, 1, key=f"cfg_min_rows_{dataset_id}"))
    elif selected_type == "unique_column":
        cfg["allow_nulls"] = st.checkbox("Allow null values", value=True, key=f"cfg_uniq_null_{dataset_id}")
    elif selected_type == "numeric_range":
        r1, r2 = st.columns(2)
        min_txt = r1.text_input("Min value (optional)", key=f"cfg_min_{dataset_id}")
        max_txt = r2.text_input("Max value (optional)", key=f"cfg_max_{dataset_id}")
        if min_txt.strip():
            cfg["min_value"] = float(min_txt.strip())
        if max_txt.strip():
            cfg["max_value"] = float(max_txt.strip())
    elif selected_type == "positive_values":
        cfg["allow_zero"] = st.checkbox("Allow zero (>= 0)", value=False, key=f"cfg_zero_{dataset_id}")
    elif selected_type == "regex_match":
        cfg["pattern"] = st.text_input("Regex pattern", value=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", key=f"cfg_regex_{dataset_id}")
    elif selected_type in {"allowed_values", "reference_values"}:
        raw_vals = st.text_input("Comma-separated values", key=f"cfg_vals_{dataset_id}")
        parsed_vals = [v.strip() for v in raw_vals.split(",") if v.strip()]
        cfg["reference_values" if selected_type == "reference_values" else "allowed_values"] = parsed_vals
    elif selected_type == "expected_type":
        cfg["expected_type"] = st.selectbox("Expected type", sorted(VALID_EXPECTED_TYPES), key=f"cfg_etype_{dataset_id}")
    elif selected_type == "date_format":
        fmt_str = st.text_input("Date format (optional strptime, e.g. %Y-%m-%d)", key=f"cfg_dfmt_{dataset_id}")
        if fmt_str.strip():
            cfg["date_format"] = fmt_str.strip()
    elif selected_type == "column_comparison":
        cc1, cc2 = st.columns(2)
        cfg["operator"] = cc1.selectbox("Operator", sorted(VALID_COMPARISON_OPS), key=f"cfg_op_{dataset_id}")
        other_choices = [c for c in col_names if c != target_col] or col_names
        cfg["other_column"] = cc2.selectbox("Compare against column", other_choices, key=f"cfg_other_{dataset_id}")
    elif selected_type == "total_equals_product":
        tc1, tc2, tc3 = st.columns(3)
        cfg["left_column"] = tc1.selectbox("Left factor column", col_names, key=f"cfg_left_{dataset_id}")
        cfg["right_column"] = tc2.selectbox("Right factor column", col_names, key=f"cfg_right_{dataset_id}")
        cfg["tolerance"] = tc3.number_input("Tolerance", 0.0, 1000.0, 0.01, 0.01, key=f"cfg_tol_{dataset_id}")
    elif selected_type == "max_age_days":
        cfg["max_age_days"] = float(st.number_input("Max age (days)", 0.1, 36500.0, 30.0, 1.0, key=f"cfg_age_{dataset_id}"))
        cfg["allow_future"] = st.checkbox("Allow future dates", value=False, key=f"cfg_future_{dataset_id}")

    n1, n2, n3 = st.columns([2, 1, 1])
    new_name = n1.text_input("Rule name", key=f"new_rule_name_{dataset_id}")
    new_sev = n2.selectbox("Severity", [s.value for s in RuleSeverity], key=f"new_rule_sev_{dataset_id}")
    new_weight = n3.number_input("Weight", 0.5, 100.0, 10.0, 1.0, key=f"new_rule_wt_{dataset_id}")

    if st.button("Add rule", type="primary", key=f"add_rule_btn_{dataset_id}"):
        try:
            call_db(
                create_validation_rule,
                user,
                dataset_id,
                name=new_name,
                dimension=dimension,
                rule_type=selected_type,
                column_name=target_col,
                config=cfg,
                severity=RuleSeverity(new_sev),
                weight=float(new_weight),
                enabled=True,
            )
        except (DatabaseUnavailable, PermissionDenied, QualityError, ValueError) as exc:
            st.error(str(exc))
            return
        st.success(f"Added rule '{new_name}'.")
        st.rerun()


def _render_history_and_compare(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    runs: list[ValidationRunSummary],
) -> None:
    if not runs:
        st.info("No validation runs recorded yet.")
        return

    st.dataframe(
        [
            {
                "Timestamp": r.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "Version": f"v{r.version_number}",
                "Score": f"{r.quality_score:.2f}%" if r.quality_score is not None else "Not scored",
                "Critical failure": r.has_critical_failure,
                "Passed": r.passed_count,
                "Failed": r.failed_count,
                "Warnings": r.warning_count,
                "Skipped": r.skipped_count,
                "Unavailable": r.unavailable_count,
            }
            for r in runs
        ],
        hide_index=True,
        width="stretch",
    )

    scored_runs = [r for r in reversed(runs) if r.quality_score is not None]
    if len(scored_runs) >= 2:
        trend_fig = go.Figure(
            data=[
                go.Scatter(
                    x=[r.created_at.strftime("%Y-%m-%d %H:%M:%S") for r in scored_runs],
                    y=[r.quality_score for r in scored_runs],
                    mode="lines+markers",
                    line=dict(color=_FOREST, width=3),
                    marker=dict(size=8, color=_SAGE),
                )
            ]
        )
        trend_fig.update_layout(
            title="Quality score trend",
            xaxis_title="Run timestamp",
            yaxis_title="Score (%)",
            yaxis_range=[0, 105],
            paper_bgcolor="#FFFDF8",
            plot_bgcolor="#FFFDF8",
            margin=dict(l=20, r=20, t=45, b=20),
            height=280,
        )
        st.plotly_chart(trend_fig, use_container_width=True)

    if len(runs) < 2:
        st.info("Run validation at least twice to compare historical quality runs.")
        return

    st.subheader("Compare validation runs")
    run_map = {
        f"{r.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} · v{r.version_number} ({str(r.id)[:8]})": r.id
        for r in runs
    }
    labels = list(run_map.keys())
    c1, c2 = st.columns(2)
    base_label = c1.selectbox("Baseline (older)", labels, index=len(labels) - 1, key=f"val_cmp_base_{dataset_id}")
    curr_label = c2.selectbox("Current (newer)", labels, index=0, key=f"val_cmp_curr_{dataset_id}")

    try:
        cmp_res = call_db(compare_validation_history, user, dataset_id, run_map[base_label], run_map[curr_label])
    except (DatabaseUnavailable, PermissionDenied, QualityError) as exc:
        st.error(str(exc))
        return

    diff = cmp_res.comparison
    score_after = diff["quality_score_after"]
    score_delta = diff["quality_score_delta"]
    st.metric(
        "Quality score",
        f"{score_after:.2f}%" if score_after is not None else "Not scored",
        delta=f"{score_delta:+.2f}%" if score_delta is not None else None,
    )

    if diff["dimension_deltas"]:
        st.subheader("Dimension score changes")
        st.dataframe(diff["dimension_deltas"], hide_index=True, width="stretch")

    if diff["newly_failing_rules"]:
        st.subheader("Newly failing rules")
        st.dataframe(diff["newly_failing_rules"], hide_index=True, width="stretch")

    if diff["resolved_failures"]:
        st.subheader("Resolved failures")
        st.dataframe(diff["resolved_failures"], hide_index=True, width="stretch")

    if diff["failure_count_changes"]:
        st.subheader("Rule failure-count changes")
        st.dataframe(diff["failure_count_changes"], hide_index=True, width="stretch")
