"""Exploratory Data Analysis, configurable KPI engine, Plotly charts, and safe SQL."""

from __future__ import annotations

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
    FilterSpec,
    apply_filters,
    compute_eda,
    compute_groupby,
    compute_time_trend,
)
from backend.analytics.kpi import ColumnMapping, CustomKpiSpec, calculate_kpis
from backend.analytics.sql_guard import SqlValidationResult, validate_readonly_sql

__all__ = [
    "ColumnMapping",
    "CustomKpiSpec",
    "FilterSpec",
    "SqlValidationResult",
    "apply_filters",
    "build_bar_chart",
    "build_box_plot",
    "build_correlation_heatmap",
    "build_histogram",
    "build_line_chart",
    "build_pie_chart",
    "build_scatter_plot",
    "build_time_series_chart",
    "calculate_kpis",
    "compute_eda",
    "compute_groupby",
    "compute_time_trend",
    "validate_readonly_sql",
]
