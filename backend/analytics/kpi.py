"""Configurable Business KPI Engine with explicit column mapping and formula reporting."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from backend.analytics.eda import ALLOWED_AGGREGATIONS, compute_groupby, compute_time_trend


@dataclass(frozen=True)
class ColumnMapping:
    """Explicit user mapping from dataset columns to optional business concepts."""

    revenue_col: str | None = None
    quantity_col: str | None = None
    unit_price_col: str | None = None
    order_id_col: str | None = None
    customer_id_col: str | None = None
    product_col: str | None = None
    category_col: str | None = None
    region_col: str | None = None
    date_col: str | None = None


@dataclass(frozen=True)
class CustomKpiSpec:
    """User-defined metric calculation applicable to any dataset structure."""

    name: str
    column: str
    aggregation: str = "sum"
    group_by: str | None = None


def calculate_kpis(
    df: pd.DataFrame,
    mapping: ColumnMapping | None = None,
    custom_kpis: list[CustomKpiSpec] | None = None,
) -> dict[str, Any]:
    """Calculate only KPIs supported by existing, type-valid mapped columns."""
    m = mapping or ColumnMapping()
    kpis: dict[str, dict[str, Any]] = {}
    breakdowns: dict[str, list[dict[str, Any]]] = {}
    unavailable: list[dict[str, str]] = []

    kpis["record_count"] = {
        "label": "Total records",
        "value": int(len(df)),
        "formula": "COUNT(*)",
    }

    if len(df) == 0:
        unavailable.append({"kpi": "All metric KPIs", "reason": "Filtered dataset has 0 rows."})
        return {"kpis": kpis, "breakdowns": breakdowns, "unavailable": unavailable}

    work = df
    revenue_series, revenue_formula, revenue_err = _resolve_revenue_series(work, m)
    if revenue_err:
        unavailable.append({"kpi": "Revenue KPIs", "reason": revenue_err})

    total_revenue: float | None = None
    if revenue_series is not None:
        total_revenue = round(float(revenue_series.sum()), 2)
        kpis["total_revenue"] = {
            "label": "Total revenue",
            "value": total_revenue,
            "formula": revenue_formula,
        }

    total_orders: int | None = None
    if m.order_id_col:
        if m.order_id_col in work.columns:
            total_orders = int(work[m.order_id_col].dropna().nunique())
            kpis["total_orders"] = {
                "label": "Total orders",
                "value": total_orders,
                "formula": f"COUNT(DISTINCT {m.order_id_col})",
            }
        else:
            unavailable.append({"kpi": "total_orders", "reason": f"Mapped column '{m.order_id_col}' not found."})
    else:
        unavailable.append({"kpi": "total_orders", "reason": "Map an Order ID column to calculate distinct orders."})

    if total_revenue is not None and total_orders is not None:
        if total_orders > 0:
            kpis["average_order_value"] = {
                "label": "Average order value",
                "value": round(total_revenue / total_orders, 2),
                "formula": f"({revenue_formula}) / COUNT(DISTINCT {m.order_id_col})",
            }
        else:
            unavailable.append({"kpi": "average_order_value", "reason": "Total orders is 0."})
    elif total_revenue is None or total_orders is None:
        unavailable.append({"kpi": "average_order_value", "reason": "Requires both a numeric revenue metric and Order ID column."})

    if m.customer_id_col:
        if m.customer_id_col in work.columns:
            cust_count = int(work[m.customer_id_col].dropna().nunique())
            kpis["customer_count"] = {
                "label": "Customer count",
                "value": cust_count,
                "formula": f"COUNT(DISTINCT {m.customer_id_col})",
            }
            if m.order_id_col and m.order_id_col in work.columns and cust_count > 0:
                orders_per_cust = (
                    work.dropna(subset=[m.customer_id_col, m.order_id_col])
                    .groupby(m.customer_id_col)[m.order_id_col]
                    .nunique()
                )
                repeat_count = int((orders_per_cust >= 2).sum())
                retention_pct = round((repeat_count / cust_count) * 100.0, 2)
                kpis["customer_retention_rate"] = {
                    "label": "Repeat customer rate (%)",
                    "value": retention_pct,
                    "formula": f"100 * COUNT(customers with >= 2 distinct {m.order_id_col}) / COUNT(DISTINCT {m.customer_id_col})",
                }
            else:
                unavailable.append(
                    {
                        "kpi": "customer_retention_rate",
                        "reason": "Requires both Customer ID and Order ID columns.",
                    }
                )
        else:
            unavailable.append({"kpi": "customer_count", "reason": f"Mapped column '{m.customer_id_col}' not found."})
    else:
        unavailable.append({"kpi": "customer_count", "reason": "Map a Customer ID column to calculate unique customers."})

    # Dimension breakdowns when revenue (or row count) and dimension column exist
    if revenue_series is not None:
        rev_df = work.copy()
        rev_df["_idq_revenue"] = revenue_series
        for key, col_name, label in (
            ("product_performance", m.product_col, "Product"),
            ("category_performance", m.category_col, "Category"),
            ("regional_performance", m.region_col, "Region"),
        ):
            if not col_name:
                unavailable.append({"kpi": key, "reason": f"Map a {label} column to view {label.lower()} breakdown."})
                continue
            if col_name not in rev_df.columns:
                unavailable.append({"kpi": key, "reason": f"Mapped column '{col_name}' not found."})
                continue
            grouped = compute_groupby(rev_df, [col_name], "_idq_revenue", "sum", sort_desc=True, limit=25)
            for item in grouped:
                item["revenue_share_pct"] = round((item["value"] / total_revenue) * 100.0, 2) if total_revenue else 0.0
            breakdowns[key] = grouped

        if m.date_col:
            if m.date_col in rev_df.columns:
                try:
                    breakdowns["monthly_revenue"] = compute_time_trend(
                        rev_df, m.date_col, "_idq_revenue", agg_func="sum", freq="ME"
                    )
                except Exception as exc:
                    unavailable.append({"kpi": "monthly_revenue", "reason": str(exc)})
            else:
                unavailable.append({"kpi": "monthly_revenue", "reason": f"Mapped date column '{m.date_col}' not found."})
        else:
            unavailable.append({"kpi": "monthly_revenue", "reason": "Map a Date column to compute monthly revenue trend."})

    # Custom user-defined KPIs for arbitrary schemas
    for spec in custom_kpis or []:
        if not spec.name.strip():
            continue
        if spec.column not in work.columns:
            unavailable.append({"kpi": spec.name, "reason": f"Column '{spec.column}' does not exist."})
            continue
        if spec.aggregation not in ALLOWED_AGGREGATIONS:
            unavailable.append({"kpi": spec.name, "reason": f"Unsupported aggregation '{spec.aggregation}'."})
            continue
        if spec.group_by:
            if spec.group_by not in work.columns:
                unavailable.append({"kpi": spec.name, "reason": f"Group-by column '{spec.group_by}' does not exist."})
                continue
            try:
                breakdowns[f"custom:{spec.name}"] = compute_groupby(
                    work, [spec.group_by], spec.column, spec.aggregation, sort_desc=True, limit=25
                )
            except Exception as exc:
                unavailable.append({"kpi": spec.name, "reason": str(exc)})
        else:
            val, err = _scalar_kpi(work[spec.column], spec.aggregation)
            if err:
                unavailable.append({"kpi": spec.name, "reason": err})
            else:
                kpis[f"custom:{spec.name}"] = {
                    "label": spec.name,
                    "value": val,
                    "formula": f"{spec.aggregation.upper()}({spec.column})",
                }

    return {"kpis": kpis, "breakdowns": breakdowns, "unavailable": unavailable}


def _resolve_revenue_series(df: pd.DataFrame, m: ColumnMapping) -> tuple[pd.Series | None, str, str | None]:
    if m.revenue_col:
        if m.revenue_col not in df.columns:
            return None, "", f"Mapped revenue column '{m.revenue_col}' does not exist."
        if pd.api.types.is_bool_dtype(df[m.revenue_col]):
            return None, "", f"Column '{m.revenue_col}' is boolean, not numeric."
        num = pd.to_numeric(df[m.revenue_col], errors="coerce")
        if num.dropna().empty:
            return None, "", f"Column '{m.revenue_col}' contains no numeric values."
        return num.fillna(0.0), f"SUM({m.revenue_col})", None

    if m.quantity_col and m.unit_price_col:
        if m.quantity_col not in df.columns or m.unit_price_col not in df.columns:
            return None, "", "Mapped quantity or unit price column does not exist."
        qty = pd.to_numeric(df[m.quantity_col], errors="coerce")
        price = pd.to_numeric(df[m.unit_price_col], errors="coerce")
        if qty.dropna().empty or price.dropna().empty:
            return None, "", "Quantity and unit price columns must be numeric."
        return (qty.fillna(0.0) * price.fillna(0.0)), f"SUM({m.quantity_col} * {m.unit_price_col})", None

    return None, "", "Map a Revenue column (or Quantity + Unit Price) to compute revenue KPIs."


def _scalar_kpi(series: pd.Series, agg_func: str) -> tuple[Any, str | None]:
    if agg_func in {"sum", "mean", "median"}:
        if pd.api.types.is_bool_dtype(series):
            return None, f"Column '{series.name}' is boolean; cannot compute {agg_func}."
        num = pd.to_numeric(series, errors="coerce").dropna()
        if num.empty:
            return None, f"Column '{series.name}' has no numeric values for {agg_func}."
        val = getattr(num, agg_func)()
        return round(float(val), 4), None
    if agg_func == "count":
        return int(series.notna().sum()), None
    if agg_func == "nunique":
        return int(series.dropna().nunique()), None
    if agg_func in {"min", "max"}:
        non_null = series.dropna()
        if non_null.empty:
            return None, f"Column '{series.name}' has no non-null values."
        val = non_null.min() if agg_func == "min" else non_null.max()
        if hasattr(val, "item"):
            val = val.item()
        elif hasattr(val, "isoformat"):
            val = val.isoformat()
        return val, None
    return None, f"Unsupported aggregation '{agg_func}'."
