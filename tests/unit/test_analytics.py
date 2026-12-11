"""Unit tests for Phase 6 EDA, KPIs, Plotly charts, SQL AST guard, and exports."""

from __future__ import annotations

from io import BytesIO

import openpyxl
import pandas as pd
import pytest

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
from backend.analytics.eda import FilterSpec, apply_filters, compute_eda, compute_groupby, compute_time_trend
from backend.analytics.exports import analytics_to_excel_bytes, records_to_csv_bytes
from backend.analytics.kpi import ColumnMapping, CustomKpiSpec, calculate_kpis
from backend.analytics.sql_guard import validate_readonly_sql
from backend.services.errors import AnalyticsError


def test_eda_filtering_grouping_trends_and_charts() -> None:
    df = pd.DataFrame(
        {
            "order_id": ["O1", "O2", "O3", "O4", "O5"],
            "customer_id": ["C1", "C1", "C2", "C3", "C3"],
            "product": ["Widget", "Gadget", "Widget", "Bolt", "Bolt"],
            "category": ["Hardware", "Electronics", "Hardware", "Hardware", "Hardware"],
            "region": ["North", "North", "South", "East", "East"],
            "revenue": [100.0, 250.0, 50.0, 40.0, 60.0],
            "qty": [2, 5, 1, 4, 6],
            "order_date": ["2026-01-10", "2026-02-15", "2026-02-20", "2026-03-05", "2026-03-18"],
        }
    )

    filtered = apply_filters(
        df,
        FilterSpec(
            date_column="order_date",
            start_date="2026-02-01",
            end_date="2026-03-31",
            numeric_ranges=[{"column": "revenue", "min": 40.0, "max": 300.0}],
            categorical_filters=[{"column": "region", "values": ["North", "East", "South"]}],
        ),
    )
    assert len(filtered) == 4

    eda = compute_eda(df)
    assert eda["row_count"] == 5
    assert "revenue" in eda["numeric_columns"]
    assert eda["correlation"]["columns"] == ["revenue", "qty"]

    top_cats = compute_groupby(df, ["category"], "revenue", agg_func="sum", sort_desc=True, limit=2)
    assert top_cats[0]["category"] == "Electronics"
    assert top_cats[0]["value"] == 250.0

    bottom_prod = compute_groupby(df, ["product"], "revenue", agg_func="sum", sort_desc=False, limit=1)
    assert bottom_prod[0]["product"] == "Bolt"

    trend = compute_time_trend(df, "order_date", "revenue", agg_func="sum", freq="ME")
    assert [r["period"] for r in trend] == ["2026-01-31", "2026-02-28", "2026-03-31"]
    assert trend[1]["value"] == 300.0
    assert trend[1]["period_growth_pct"] == 200.0

    # Verify all Plotly chart builders succeed
    assert build_bar_chart(["A", "B"], [10, 20], "Bar", "X", "Y").data
    assert build_line_chart(["A", "B"], [10, 20], "Line", "X", "Y").data
    assert build_pie_chart(["A", "B"], [10, 20], "Pie").data
    assert build_histogram(df, "revenue").data
    assert build_box_plot(df, "revenue", "category").data
    assert build_scatter_plot(df, "qty", "revenue", "region").data
    assert build_correlation_heatmap(eda["correlation"]["columns"], eda["correlation"]["matrix"]).data
    assert build_time_series_chart(trend, "Monthly", "Revenue").data


def test_kpi_engine_calculates_valid_metrics_and_reports_unavailable() -> None:
    df = pd.DataFrame(
        {
            "order_id": ["O1", "O2", "O3", "O4"],
            "cust_id": ["C1", "C1", "C2", "C3"],
            "prod": ["P1", "P2", "P1", "P3"],
            "cat": ["A", "B", "A", "B"],
            "reg": ["North", "North", "South", "East"],
            "rev": [100.0, 50.0, 150.0, 200.0],
            "dt": ["2026-01-05", "2026-01-15", "2026-02-10", "2026-02-20"],
        }
    )
    mapping = ColumnMapping(
        revenue_col="rev",
        order_id_col="order_id",
        customer_id_col="cust_id",
        product_col="prod",
        category_col="cat",
        region_col="reg",
        date_col="dt",
    )
    res = calculate_kpis(
        df,
        mapping=mapping,
        custom_kpis=[CustomKpiSpec(name="Avg rev", column="rev", aggregation="mean")],
    )
    assert res["kpis"]["total_revenue"]["value"] == 500.0
    assert res["kpis"]["total_orders"]["value"] == 4
    assert res["kpis"]["average_order_value"]["value"] == 125.0
    assert res["kpis"]["customer_count"]["value"] == 3
    assert res["kpis"]["customer_retention_rate"]["value"] == 33.33
    assert res["kpis"]["custom:Avg rev"]["value"] == 125.0
    assert len(res["breakdowns"]["monthly_revenue"]) == 2

    # Unmapped / non-sales dataset does not invent sales KPIs
    non_sales_df = pd.DataFrame({"sensor_id": ["S1", "S2"], "temp": [22.5, 24.0]})
    non_sales_res = calculate_kpis(non_sales_df, mapping=ColumnMapping(revenue_col="sensor_id"))
    assert "total_revenue" not in non_sales_res["kpis"]
    assert len(non_sales_res["unavailable"]) >= 3

    # Exports
    csv_bytes = records_to_csv_bytes(res["breakdowns"]["category_performance"])
    assert b"cat,value,revenue_share_pct" in csv_bytes

    xlsx_bytes = analytics_to_excel_bytes(
        dataset_name="Orders",
        version_number=1,
        eda=compute_eda(df),
        kpi_result=res,
    )
    wb = openpyxl.load_workbook(BytesIO(xlsx_bytes), read_only=True)
    assert "KPI_Summary" in wb.sheetnames
    assert "Numeric_EDA" in wb.sheetnames
    wb.close()


def test_sql_ast_guard_blocks_mutations_injections_and_disallowed_tables() -> None:
    cols = ["order_id", "category", "revenue"]

    ok = validate_readonly_sql(
        "SELECT category, SUM(revenue) AS total FROM dataset WHERE revenue >= :min_rev GROUP BY category LIMIT 9999",
        allowed_tables=("dataset",),
        allowed_columns=cols,
        max_rows=200,
        provided_params={"min_rev": 10},
    )
    assert ok.applied_limit == 200
    assert "LIMIT 200" in ok.normalized_sql
    assert ok.parameter_names == ("min_rev",)

    # CTE works cleanly
    cte_ok = validate_readonly_sql(
        "WITH agg AS (SELECT category, revenue FROM dataset) SELECT category, SUM(revenue) AS total FROM agg GROUP BY category",
        allowed_tables=("dataset",),
        allowed_columns=cols,
        max_rows=100,
    )
    assert "LIMIT 100" in cte_ok.normalized_sql

    unsafe_queries = [
        "",
        "INSERT INTO dataset VALUES ('1', 'A', 10)",
        "UPDATE dataset SET revenue = 0",
        "DELETE FROM dataset",
        "DROP TABLE dataset",
        "ALTER TABLE dataset ADD COLUMN x TEXT",
        "SELECT * FROM dataset; DROP TABLE users;",
        "SELECT * FROM users",
        "SELECT * FROM public.users",
        "SELECT * FROM pg_catalog.pg_tables",
        "SELECT * FROM information_schema.columns",
        "SELECT * INTO evil_table FROM dataset",
        "SELECT pg_sleep(5) FROM dataset",
        "SELECT pg_read_file('/etc/passwd') FROM dataset",
        "SELECT secret_col FROM dataset",
    ]
    for bad_sql in unsafe_queries:
        with pytest.raises(AnalyticsError):
            validate_readonly_sql(bad_sql, allowed_tables=("dataset",), allowed_columns=cols, max_rows=100)
