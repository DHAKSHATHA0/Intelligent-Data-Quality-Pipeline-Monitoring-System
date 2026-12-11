"""Business Analytics, EDA, KPI engine, Safe SQL Assistant, and Power BI exports UI."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pandas as pd
import streamlit as st

from backend.analytics.charts import (
    build_bar_chart,
    build_box_plot,
    build_correlation_heatmap,
    build_histogram,
    build_line_chart,
    build_pie_chart,
    build_scatter_plot,
    build_time_series_chart,
)
from backend.analytics.eda import (
    ALLOWED_AGGREGATIONS,
    FilterSpec,
    apply_filters,
    compute_eda,
    compute_groupby,
    compute_time_trend,
)
from backend.analytics.exports import analytics_to_excel_bytes, records_to_csv_bytes
from backend.analytics.kpi import ColumnMapping, CustomKpiSpec
from backend.analytics.sql_guard import validate_readonly_sql
from backend.services.analytics_service import (
    compare_analytics_runs,
    execute_readonly_sql,
    get_analytics_run,
    list_analytics_runs,
    load_dataset_dataframe,
    run_analytics,
)
from backend.services.auth_service import AuthenticatedUser
from backend.services.dataset_service import get_dataset, list_datasets
from backend.services.errors import AnalyticsError, IngestionError, PermissionDenied, StorageError
from frontend.ui.db import DatabaseUnavailable, call_db


def render_analytics(user: AuthenticatedUser) -> None:
    st.title("Business Analytics & EDA")
    st.caption(
        "Explore datasets, compute KPIs from mapped columns, run AST-validated read-only SQL, "
        "and export Power BI-ready tables."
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

    selected_label = st.selectbox("Dataset", labels, index=default_idx, key="analytics_dataset_select")
    dataset_id = options[selected_label]
    st.session_state["selected_dataset_id"] = str(dataset_id)

    try:
        detail = call_db(get_dataset, user, dataset_id)
        runs = call_db(list_analytics_runs, user, dataset_id)
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.error(str(exc))
        return

    if not detail.versions:
        st.warning("No dataset versions are available.")
        return

    ver_map = {
        f"v{v.version_number} ({v.kind.value}) · {v.row_count if v.row_count is not None else '?'} rows": v
        for v in detail.versions
    }
    ver_labels = list(ver_map.keys())
    chosen_ver_label = st.selectbox("Dataset version", ver_labels, index=len(ver_labels) - 1, key=f"ana_ver_{dataset_id}")
    chosen_ver = ver_map[chosen_ver_label]

    try:
        _ds, _ver, df = call_db(load_dataset_dataframe, user, dataset_id, version_id=chosen_ver.id)
    except (DatabaseUnavailable, PermissionDenied, StorageError, IngestionError) as exc:
        st.error(str(exc))
        return

    tab_eda, tab_kpi, tab_sql, tab_history = st.tabs(
        ["EDA & Charts", "Business KPIs", "Safe SQL Assistant", "History & Power BI"]
    )

    with tab_eda:
        _render_eda_tab(user, dataset_id, chosen_ver.id, detail.summary.name, chosen_ver.version_number, df)

    with tab_kpi:
        _render_kpi_tab(user, dataset_id, chosen_ver.id, detail.summary.name, chosen_ver.version_number, df)

    with tab_sql:
        _render_sql_tab(user, dataset_id, chosen_ver.id, df)

    with tab_history:
        _render_history_tab(user, dataset_id, runs)


def _render_filter_controls(df: pd.DataFrame, prefix: str) -> FilterSpec:
    col_names = [str(c) for c in df.columns]
    with st.expander("Filters (optional)", expanded=False):
        f1, f2, f3 = st.columns(3)
        date_col = f1.selectbox("Date column", ["None", *col_names], key=f"{prefix}_fdate_col")
        start_date = f2.text_input("Start date (YYYY-MM-DD)", key=f"{prefix}_fstart")
        end_date = f3.text_input("End date (YYYY-MM-DD)", key=f"{prefix}_fend")

        numeric_ranges: list[dict[str, Any]] = []
        n1, n2, n3 = st.columns(3)
        num_col = n1.selectbox("Numeric filter column", ["None", *col_names], key=f"{prefix}_fnum_col")
        min_txt = n2.text_input("Min value", key=f"{prefix}_fmin")
        max_txt = n3.text_input("Max value", key=f"{prefix}_fmax")
        if num_col != "None" and (min_txt.strip() or max_txt.strip()):
            numeric_ranges.append(
                {
                    "column": num_col,
                    "min": float(min_txt.strip()) if min_txt.strip() else None,
                    "max": float(max_txt.strip()) if max_txt.strip() else None,
                }
            )

        categorical_filters: list[dict[str, Any]] = []
        c1, c2 = st.columns([1, 2])
        cat_col = c1.selectbox("Category filter column", ["None", *col_names], key=f"{prefix}_fcat_col")
        if cat_col != "None":
            unique_vals = sorted(df[cat_col].dropna().astype(str).unique().tolist())[:100]
            chosen_vals = c2.multiselect("Allowed values", unique_vals, key=f"{prefix}_fcat_vals")
            if chosen_vals:
                categorical_filters.append({"column": cat_col, "values": chosen_vals})

    return FilterSpec(
        date_column=None if date_col == "None" else date_col,
        start_date=start_date.strip() or None,
        end_date=end_date.strip() or None,
        numeric_ranges=numeric_ranges,
        categorical_filters=categorical_filters,
    )


def _render_eda_tab(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    version_id: uuid.UUID,
    dataset_name: str,
    version_number: int,
    df: pd.DataFrame,
) -> None:
    filters = _render_filter_controls(df, f"eda_{dataset_id}")
    try:
        filtered_df = apply_filters(df, filters)
    except AnalyticsError as exc:
        st.error(str(exc))
        return

    eda = compute_eda(filtered_df)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Filtered rows", f"{eda['row_count']:,}")
    m2.metric("Columns", eda["column_count"])
    m3.metric("Missing %", f"{eda['total_missing_pct']}%")
    m4.metric("Duplicates", f"{eda['duplicate_row_count']:,}")

    if st.button("Save EDA snapshot to analytics history", key=f"save_eda_{dataset_id}"):
        try:
            saved = call_db(run_analytics, user, dataset_id, version_id=version_id, filters=filters)
        except (DatabaseUnavailable, PermissionDenied, AnalyticsError, StorageError) as exc:
            st.error(str(exc))
        else:
            st.success(f"Saved analytics run ({str(saved.summary.id)[:8]}).")

    if eda["numeric_summary"]:
        st.subheader("Numeric descriptive statistics")
        st.dataframe(eda["numeric_summary"], hide_index=True, width="stretch")

    corr = eda["correlation"]
    if corr.get("columns"):
        st.subheader("Correlation matrix")
        st.plotly_chart(build_correlation_heatmap(corr["columns"], corr["matrix"]), use_container_width=True)

    st.subheader("Group-by & Top-N / Bottom-N explorer")
    all_cols = [str(c) for c in filtered_df.columns]
    if all_cols:
        g1, g2, g3, g4, g5 = st.columns([2, 2, 1, 1, 1])
        grp_cols = g1.multiselect("Group by", all_cols, default=all_cols[:1], key=f"gb_cols_{dataset_id}")
        metric_col = g2.selectbox("Metric column", all_cols, key=f"gb_metric_{dataset_id}")
        agg_func = g3.selectbox("Aggregation", sorted(ALLOWED_AGGREGATIONS), index=sorted(ALLOWED_AGGREGATIONS).index("count"), key=f"gb_agg_{dataset_id}")
        order_mode = g4.selectbox("Order", ["Top N", "Bottom N"], key=f"gb_order_{dataset_id}")
        top_n = int(g5.number_input("N", 1, 100, 10, 1, key=f"gb_n_{dataset_id}"))

        if grp_cols:
            try:
                gb_rows = compute_groupby(
                    filtered_df,
                    grp_cols,
                    metric_col,
                    agg_func=agg_func,
                    sort_desc=(order_mode == "Top N"),
                    limit=top_n,
                )
                st.dataframe(gb_rows, hide_index=True, width="stretch")
                if gb_rows and len(grp_cols) == 1:
                    st.plotly_chart(
                        build_bar_chart(
                            [str(r[grp_cols[0]]) for r in gb_rows],
                            [r["value"] for r in gb_rows],
                            f"{order_mode}: {agg_func}({metric_col}) by {grp_cols[0]}",
                            grp_cols[0],
                            f"{agg_func}({metric_col})",
                        ),
                        use_container_width=True,
                    )
            except AnalyticsError as exc:
                st.warning(str(exc))

    st.subheader("Interactive chart builder")
    if all_cols and len(filtered_df) > 0:
        chart_type = st.selectbox(
            "Chart type",
            ["Histogram", "Box plot", "Bar chart", "Line chart", "Scatter plot", "Pie / Donut", "Time-series trend"],
            key=f"eda_chart_type_{dataset_id}",
        )
        if chart_type == "Histogram":
            c_col = st.selectbox("Column", eda["numeric_columns"] or all_cols, key=f"hist_col_{dataset_id}")
            st.plotly_chart(build_histogram(filtered_df, c_col), use_container_width=True)
        elif chart_type == "Box plot":
            b1, b2 = st.columns(2)
            num_c = b1.selectbox("Numeric column", eda["numeric_columns"] or all_cols, key=f"box_num_{dataset_id}")
            grp_c = b2.selectbox("Group by (optional)", ["None", *all_cols], key=f"box_grp_{dataset_id}")
            st.plotly_chart(build_box_plot(filtered_df, num_c, None if grp_c == "None" else grp_c), use_container_width=True)
        elif chart_type in {"Bar chart", "Line chart", "Pie / Donut"}:
            x1, x2 = st.columns(2)
            cat_c = x1.selectbox("Category / X column", all_cols, key=f"cat_x_{dataset_id}")
            val_c = x2.selectbox("Numeric value column", eda["numeric_columns"] or all_cols, key=f"cat_y_{dataset_id}")
            try:
                agg_mode = "sum" if val_c in eda["numeric_columns"] else "count"
                rows = compute_groupby(filtered_df, [cat_c], val_c, agg_func=agg_mode, limit=15)
                xs = [str(r[cat_c]) for r in rows]
                ys = [r["value"] for r in rows]
                if chart_type == "Bar chart":
                    st.plotly_chart(build_bar_chart(xs, ys, f"{val_c} by {cat_c}", cat_c, val_c), use_container_width=True)
                elif chart_type == "Line chart":
                    st.plotly_chart(build_line_chart(xs, ys, f"{val_c} across {cat_c}", cat_c, val_c), use_container_width=True)
                else:
                    st.plotly_chart(build_pie_chart(xs, ys, f"{val_c} share by {cat_c}"), use_container_width=True)
            except AnalyticsError as exc:
                st.warning(str(exc))
        elif chart_type == "Scatter plot":
            s1, s2, s3 = st.columns(3)
            x_c = s1.selectbox("X column", eda["numeric_columns"] or all_cols, key=f"scat_x_{dataset_id}")
            y_c = s2.selectbox("Y column", eda["numeric_columns"] or all_cols, index=min(1, len(eda["numeric_columns"] or all_cols) - 1), key=f"scat_y_{dataset_id}")
            clr_c = s3.selectbox("Color group (optional)", ["None", *all_cols], key=f"scat_c_{dataset_id}")
            st.plotly_chart(build_scatter_plot(filtered_df, x_c, y_c, None if clr_c == "None" else clr_c), use_container_width=True)
        elif chart_type == "Time-series trend":
            t1, t2, t3 = st.columns(3)
            dt_c = t1.selectbox("Date column", eda["date_columns"] or all_cols, key=f"ts_dt_{dataset_id}")
            m_c = t2.selectbox("Metric column (optional = count)", ["Row count", *all_cols], key=f"ts_m_{dataset_id}")
            freq = t3.selectbox("Frequency", ["D", "W", "ME", "QE", "YE"], index=2, key=f"ts_freq_{dataset_id}")
            try:
                trend_rows = compute_time_trend(
                    filtered_df,
                    dt_c,
                    None if m_c == "Row count" else m_c,
                    agg_func="sum" if m_c in eda["numeric_columns"] else "count",
                    freq=freq,
                )
                st.plotly_chart(
                    build_time_series_chart(trend_rows, f"Trend ({freq})", "Count" if m_c == "Row count" else m_c),
                    use_container_width=True,
                )
            except AnalyticsError as exc:
                st.warning(str(exc))


def _render_kpi_tab(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    version_id: uuid.UUID,
    dataset_name: str,
    version_number: int,
    df: pd.DataFrame,
) -> None:
    col_names = ["(Not mapped)", *[str(c) for c in df.columns]]
    st.caption("Map columns from your dataset to calculate business KPIs. Unmapped metrics are never fabricated.")

    c1, c2, c3 = st.columns(3)
    rev_col = c1.selectbox("Revenue / Amount", col_names, key=f"kpi_rev_{dataset_id}")
    qty_col = c2.selectbox("Quantity (if no Revenue col)", col_names, key=f"kpi_qty_{dataset_id}")
    price_col = c3.selectbox("Unit price (if no Revenue col)", col_names, key=f"kpi_price_{dataset_id}")

    c4, c5, c6 = st.columns(3)
    ord_col = c4.selectbox("Order ID", col_names, key=f"kpi_ord_{dataset_id}")
    cust_col = c5.selectbox("Customer ID", col_names, key=f"kpi_cust_{dataset_id}")
    date_col = c6.selectbox("Order / Event Date", col_names, key=f"kpi_date_{dataset_id}")

    c7, c8, c9 = st.columns(3)
    prod_col = c7.selectbox("Product", col_names, key=f"kpi_prod_{dataset_id}")
    cat_col = c8.selectbox("Category", col_names, key=f"kpi_cat_{dataset_id}")
    reg_col = c9.selectbox("Region", col_names, key=f"kpi_reg_{dataset_id}")

    mapping = ColumnMapping(
        revenue_col=None if rev_col == "(Not mapped)" else rev_col,
        quantity_col=None if qty_col == "(Not mapped)" else qty_col,
        unit_price_col=None if price_col == "(Not mapped)" else price_col,
        order_id_col=None if ord_col == "(Not mapped)" else ord_col,
        customer_id_col=None if cust_col == "(Not mapped)" else cust_col,
        product_col=None if prod_col == "(Not mapped)" else prod_col,
        category_col=None if cat_col == "(Not mapped)" else cat_col,
        region_col=None if reg_col == "(Not mapped)" else reg_col,
        date_col=None if date_col == "(Not mapped)" else date_col,
    )

    with st.expander("Add custom KPI (optional)"):
        k1, k2, k3, k4 = st.columns(4)
        ck_name = k1.text_input("KPI label", key=f"ck_name_{dataset_id}")
        ck_col = k2.selectbox("Column", [str(c) for c in df.columns], key=f"ck_col_{dataset_id}")
        ck_agg = k3.selectbox("Aggregation", sorted(ALLOWED_AGGREGATIONS), key=f"ck_agg_{dataset_id}")
        ck_grp = k4.selectbox("Group by (optional)", col_names, key=f"ck_grp_{dataset_id}")
        custom_kpis = (
            [
                CustomKpiSpec(
                    name=ck_name.strip(),
                    column=ck_col,
                    aggregation=ck_agg,
                    group_by=None if ck_grp == "(Not mapped)" else ck_grp,
                )
            ]
            if ck_name.strip()
            else []
        )

    if st.button("Calculate & save KPI run", type="primary", key=f"run_kpi_btn_{dataset_id}"):
        with st.spinner("Calculating KPIs..."):
            try:
                run_detail = call_db(
                    run_analytics,
                    user,
                    dataset_id,
                    version_id=version_id,
                    mapping=mapping,
                    custom_kpis=custom_kpis,
                )
            except (DatabaseUnavailable, PermissionDenied, AnalyticsError, StorageError) as exc:
                st.error(str(exc))
                return
        st.session_state[f"latest_kpi_detail_{dataset_id}"] = run_detail
        st.success(f"Analytics run saved ({str(run_detail.summary.id)[:8]}).")

    run_detail = st.session_state.get(f"latest_kpi_detail_{dataset_id}")
    if run_detail is None:
        return

    kpi_res = run_detail.metrics["kpis"]
    eda_res = run_detail.metrics["eda"]
    kpi_items = kpi_res.get("kpis", {})

    if kpi_items:
        cols = st.columns(min(4, len(kpi_items)))
        for idx, (_key, item) in enumerate(kpi_items.items()):
            cols[idx % len(cols)].metric(item["label"], item["value"])
        with st.expander("KPI formulas"):
            st.dataframe(
                [{"KPI": v["label"], "Value": v["value"], "Formula": v["formula"]} for v in kpi_items.values()],
                hide_index=True,
                width="stretch",
            )

    for b_key, b_rows in kpi_res.get("breakdowns", {}).items():
        if b_rows:
            st.subheader(b_key.replace("_", " ").replace("custom:", "Custom KPI: ").title())
            st.dataframe(b_rows, hide_index=True, width="stretch")

    if kpi_res.get("unavailable"):
        with st.expander("Unavailable KPIs (missing or unmapped columns)"):
            st.dataframe(kpi_res["unavailable"], hide_index=True, width="stretch")

    excel_bytes = analytics_to_excel_bytes(
        dataset_name=dataset_name,
        version_number=version_number,
        eda=eda_res,
        kpi_result=kpi_res,
    )
    st.download_button(
        "Export analytics workbook (.xlsx for Power BI)",
        data=excel_bytes,
        file_name=f"{dataset_name.replace(' ', '_')}_v{version_number}_analytics.xlsx",
        key=f"dl_ana_xlsx_{dataset_id}",
    )


def _render_sql_tab(
    user: AuthenticatedUser,
    dataset_id: uuid.UUID,
    version_id: uuid.UUID,
    df: pd.DataFrame,
) -> None:
    st.caption(
        "AST-validated read-only PostgreSQL assistant querying temporary table `dataset` "
        "(SELECT only, row-limited, and timeout-protected)."
    )
    cols = [str(c) for c in df.columns]
    first_col = cols[0] if cols else "*"
    presets = {
        "Preview first 20 rows": "SELECT * FROM dataset LIMIT 20",
        "Total row count": "SELECT COUNT(*) AS total_rows FROM dataset",
        f"Group by {first_col}": f'SELECT "{first_col}", COUNT(*) AS row_count FROM dataset GROUP BY "{first_col}" ORDER BY row_count DESC LIMIT 20',
    }
    preset_choice = st.selectbox("Preset SQL template", list(presets.keys()), key=f"sql_preset_{dataset_id}")
    raw_sql = st.text_area("SQL query (SELECT only)", value=presets[preset_choice], height=120, key=f"sql_editor_{dataset_id}")
    params_text = st.text_input("Optional JSON parameters (e.g. {\"min_val\": 10})", value="{}", key=f"sql_params_{dataset_id}")
    row_limit = int(st.number_input("Row limit", 1, 500, 100, 10, key=f"sql_limit_{dataset_id}"))

    if st.button("Execute read-only SQL", type="primary", key=f"sql_run_btn_{dataset_id}"):
        try:
            params = json.loads(params_text or "{}")
            if not isinstance(params, dict):
                raise ValueError("Parameters must be a JSON object.")
            validated = validate_readonly_sql(
                raw_sql,
                allowed_tables=("dataset",),
                allowed_columns=cols,
                max_rows=row_limit,
                provided_params=params,
            )
            st.code(validated.normalized_sql, language="sql")
            res = call_db(
                execute_readonly_sql,
                user,
                dataset_id,
                raw_sql,
                version_id=version_id,
                params=params,
                row_limit=row_limit,
            )
        except (ValueError, AnalyticsError, DatabaseUnavailable, PermissionDenied, StorageError) as exc:
            st.error(str(exc))
            return

        st.session_state[f"sql_result_{dataset_id}"] = res

    sql_res = st.session_state.get(f"sql_result_{dataset_id}")
    if sql_res is not None:
        st.success(f"Returned {sql_res.row_count} row(s) in {sql_res.duration_ms} ms (limit {sql_res.applied_limit}).")
        st.dataframe(sql_res.rows, hide_index=True, width="stretch")
        if sql_res.rows:
            st.download_button(
                "Download SQL results (.csv)",
                data=records_to_csv_bytes(sql_res.rows),
                file_name=f"sql_query_v{version_id}.csv",
                key=f"dl_sql_csv_{dataset_id}",
            )


def _render_history_tab(user: AuthenticatedUser, dataset_id: uuid.UUID, runs: list[Any]) -> None:
    st.subheader("Power BI PostgreSQL reporting views")
    st.write(
        {
            "Reporting views": ["pbi_dataset_overview", "pbi_validation_summary", "pbi_analytics_kpis"],
            "Documentation": "See powerbi/README.md for Power BI Desktop connection steps.",
        }
    )

    st.subheader("Analytics run history")
    if not runs:
        st.info("No analytics runs have been persisted for this dataset yet.")
        return

    st.dataframe(
        [
            {
                "Run ID": str(r.id)[:8],
                "Timestamp": r.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
                "Version": f"v{r.version_number}",
                "Status": r.status.value,
            }
            for r in runs
        ],
        hide_index=True,
        width="stretch",
    )

    if len(runs) >= 2:
        run_map = {f"{r.created_at.strftime('%Y-%m-%d %H:%M:%S UTC')} · v{r.version_number} ({str(r.id)[:8]})": r.id for r in runs}
        labels = list(run_map.keys())
        c1, c2 = st.columns(2)
        b_lbl = c1.selectbox("Baseline run", labels, index=len(labels) - 1, key=f"ana_cmp_b_{dataset_id}")
        c_lbl = c2.selectbox("Current run", labels, index=0, key=f"ana_cmp_c_{dataset_id}")
        try:
            cmp_data = call_db(compare_analytics_runs, user, dataset_id, run_map[b_lbl], run_map[c_lbl])
            if cmp_data["kpi_deltas"]:
                st.dataframe(cmp_data["kpi_deltas"], hide_index=True, width="stretch")
        except (DatabaseUnavailable, PermissionDenied, AnalyticsError) as exc:
            st.error(str(exc))
