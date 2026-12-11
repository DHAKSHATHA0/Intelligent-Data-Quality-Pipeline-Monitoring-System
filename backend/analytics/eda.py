"""Exploratory Data Analysis, filtering, grouping, correlation, and trend calculation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from backend.profiling.profiler import DataProfiler
from backend.services.errors import AnalyticsError

ALLOWED_AGGREGATIONS: frozenset[str] = frozenset({"sum", "mean", "median", "count", "min", "max", "nunique"})
ALLOWED_FREQS: dict[str, str] = {"D": "D", "W": "W", "M": "ME", "ME": "ME", "Q": "QE", "QE": "QE", "Y": "YE", "YE": "YE"}


@dataclass(frozen=True)
class FilterSpec:
    """Declarative dataset filter applied before EDA or KPI computation."""

    date_column: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    numeric_ranges: list[dict[str, Any]] = field(default_factory=list)
    categorical_filters: list[dict[str, Any]] = field(default_factory=list)


def apply_filters(df: pd.DataFrame, filters: FilterSpec | None) -> pd.DataFrame:
    """Filter `df` by date range, numeric intervals, and categorical allow-lists."""
    if filters is None:
        return df

    mask = pd.Series(True, index=df.index)

    if filters.date_column and (filters.start_date or filters.end_date):
        if filters.date_column not in df.columns:
            raise AnalyticsError(f"Filter date column '{filters.date_column}' does not exist.", "invalid_filter")
        parsed = pd.to_datetime(df[filters.date_column], errors="coerce", format="mixed")
        if filters.start_date:
            start_ts = pd.to_datetime(filters.start_date, errors="coerce")
            if pd.isna(start_ts):
                raise AnalyticsError("Invalid start_date filter.", "invalid_filter")
            mask = mask & (parsed >= start_ts)
        if filters.end_date:
            end_ts = pd.to_datetime(filters.end_date, errors="coerce")
            if pd.isna(end_ts):
                raise AnalyticsError("Invalid end_date filter.", "invalid_filter")
            mask = mask & (parsed <= end_ts)

    for nr in filters.numeric_ranges:
        col = nr.get("column")
        if not col or col not in df.columns:
            raise AnalyticsError(f"Filter numeric column '{col}' does not exist.", "invalid_filter")
        num = pd.to_numeric(df[col], errors="coerce")
        if nr.get("min") is not None:
            mask = mask & (num >= float(nr["min"]))
        if nr.get("max") is not None:
            mask = mask & (num <= float(nr["max"]))

    for cf in filters.categorical_filters:
        col = cf.get("column")
        values = cf.get("values")
        if not col or col not in df.columns:
            raise AnalyticsError(f"Filter categorical column '{col}' does not exist.", "invalid_filter")
        if values:
            allowed = {str(v) for v in values}
            mask = mask & df[col].astype(str).isin(allowed)

    return df.loc[mask].copy()


def compute_eda(
    df: pd.DataFrame,
    *,
    cached_profile: dict[str, Any] | None = None,
    max_categories: int = 15,
) -> dict[str, Any]:
    """Compute EDA metrics, reusing `cached_profile` when available."""
    profile = cached_profile if cached_profile is not None else DataProfiler(max_categories=max_categories).profile_dataframe(df)
    ds_summary = profile.get("dataset", {})
    col_profiles = profile.get("columns", [])

    numeric_cols: list[str] = []
    categorical_cols: list[str] = []
    date_cols: list[str] = []
    numeric_summary: list[dict[str, Any]] = []
    categorical_summary: list[dict[str, Any]] = []
    missing_summary: list[dict[str, Any]] = []

    for col in col_profiles:
        name = col["name"]
        inferred = col["inferred_type"]
        missing_summary.append(
            {
                "column": name,
                "inferred_type": inferred,
                "missing_count": col["missing_count"],
                "missing_pct": col["missing_pct"],
            }
        )
        if inferred in {"integer", "float"} and col.get("numeric"):
            numeric_cols.append(name)
            num = col["numeric"]
            p10, p90, skew = _extra_numeric_metrics(df[name]) if name in df.columns and len(df) > 0 else (None, None, None)
            numeric_summary.append(
                {
                    "column": name,
                    "count": num["count"],
                    "mean": num["mean"],
                    "median": num["median"],
                    "std": num["std"],
                    "min": num["min"],
                    "p10": p10,
                    "q25": num["q25"],
                    "q75": num["q75"],
                    "p90": p90,
                    "max": num["max"],
                    "skewness": skew,
                }
            )
        elif inferred in {"categorical", "boolean", "text"} and col.get("categorical"):
            categorical_cols.append(name)
            categorical_summary.append(
                {
                    "column": name,
                    "unique_count": col["unique_count"],
                    "top_values": col["categorical"]["top_values"][:max_categories],
                }
            )
        elif inferred == "datetime":
            date_cols.append(name)

    correlation = _compute_correlation_matrix(df, numeric_cols)

    return {
        "row_count": int(ds_summary.get("row_count", len(df))),
        "column_count": int(ds_summary.get("column_count", len(df.columns))),
        "total_missing_pct": float(ds_summary.get("total_missing_pct", 0.0)),
        "duplicate_row_count": int(ds_summary.get("duplicate_row_count", 0)),
        "reused_profiling_snapshot": cached_profile is not None,
        "numeric_columns": numeric_cols,
        "categorical_columns": categorical_cols,
        "date_columns": date_cols,
        "numeric_summary": numeric_summary,
        "categorical_summary": categorical_summary,
        "missing_summary": missing_summary,
        "correlation": correlation,
    }


def compute_groupby(
    df: pd.DataFrame,
    group_by_cols: list[str],
    metric_col: str,
    agg_func: str = "sum",
    *,
    sort_desc: bool = True,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Aggregate `metric_col` across `group_by_cols` and return Top-N or Bottom-N rows."""
    if not group_by_cols:
        raise AnalyticsError("Select at least one group-by column.", "invalid_groupby")
    for col in [*group_by_cols, metric_col]:
        if col not in df.columns:
            raise AnalyticsError(f"Column '{col}' does not exist.", "invalid_groupby")
    if agg_func not in ALLOWED_AGGREGATIONS:
        raise AnalyticsError(f"Unsupported aggregation '{agg_func}'.", "invalid_groupby")
    if len(df) == 0:
        return []

    work = df[[*group_by_cols, metric_col]].copy() if metric_col not in group_by_cols else df[group_by_cols].copy()
    if agg_func in {"sum", "mean", "median"}:
        work[metric_col] = pd.to_numeric(work[metric_col], errors="coerce")
        if work[metric_col].dropna().empty:
            raise AnalyticsError(f"Column '{metric_col}' must be numeric for '{agg_func}' aggregation.", "invalid_column_type")

    grouped = work.groupby(group_by_cols, dropna=False)[metric_col].agg(agg_func).reset_index(name="value")
    grouped = grouped.dropna(subset=["value"])
    grouped = grouped.sort_values(by="value", ascending=not sort_desc).head(max(1, min(limit, 500)))

    rows: list[dict[str, Any]] = []
    for rec in grouped.to_dict(orient="records"):
        clean: dict[str, Any] = {}
        for k, v in rec.items():
            if pd.isna(v):
                clean[str(k)] = None
            elif hasattr(v, "item"):
                clean[str(k)] = round(float(v.item()), 4) if isinstance(v.item(), float) else v.item()
            else:
                clean[str(k)] = round(v, 4) if isinstance(v, float) else v
        rows.append(clean)
    return rows


def compute_time_trend(
    df: pd.DataFrame,
    date_col: str,
    metric_col: str | None = None,
    *,
    agg_func: str = "sum",
    freq: str = "ME",
) -> list[dict[str, Any]]:
    """Aggregate dataset rows or a numeric metric by date bucket (`D`, `W`, `ME`, `QE`, `YE`)."""
    if date_col not in df.columns:
        raise AnalyticsError(f"Date column '{date_col}' does not exist.", "invalid_trend")
    pandas_freq = ALLOWED_FREQS.get(freq)
    if pandas_freq is None:
        raise AnalyticsError(f"Unsupported date frequency '{freq}'.", "invalid_trend")
    if len(df) == 0:
        return []

    parsed_dates = pd.to_datetime(df[date_col], errors="coerce", format="mixed")
    valid_mask = parsed_dates.notna()
    if not valid_mask.any():
        raise AnalyticsError(f"Column '{date_col}' has no parseable dates.", "invalid_column_type")

    if metric_col is None:
        temp = pd.DataFrame({"_dt": parsed_dates[valid_mask], "_val": 1})
        grouped = temp.set_index("_dt").resample(pandas_freq)["_val"].agg(["count"]).reset_index()
        grouped.rename(columns={"count": "value"}, inplace=True)
        grouped["record_count"] = grouped["value"]
    else:
        if metric_col not in df.columns:
            raise AnalyticsError(f"Metric column '{metric_col}' does not exist.", "invalid_trend")
        if agg_func not in ALLOWED_AGGREGATIONS:
            raise AnalyticsError(f"Unsupported aggregation '{agg_func}'.", "invalid_trend")
        vals = pd.to_numeric(df.loc[valid_mask, metric_col], errors="coerce") if agg_func in {"sum", "mean", "median"} else df.loc[valid_mask, metric_col]
        temp = pd.DataFrame({"_dt": parsed_dates[valid_mask], "_val": vals}).dropna(subset=["_val"])
        if temp.empty:
            raise AnalyticsError(f"Metric column '{metric_col}' has no valid values to aggregate.", "invalid_column_type")
        resampler = temp.set_index("_dt").resample(pandas_freq)["_val"]
        grouped = resampler.agg(agg_func).reset_index(name="value")
        counts = temp.set_index("_dt").resample(pandas_freq)["_val"].count().reset_index(name="record_count")
        grouped["record_count"] = counts["record_count"]

    grouped = grouped.dropna(subset=["value"])
    rows: list[dict[str, Any]] = []
    prev_val: float | None = None
    for _, row in grouped.iterrows():
        val = float(row["value"])
        growth_pct = None
        if prev_val is not None and prev_val != 0:
            growth_pct = round(((val - prev_val) / abs(prev_val)) * 100.0, 2)
        rows.append(
            {
                "period": row["_dt"].strftime("%Y-%m-%d"),
                "value": round(val, 4),
                "record_count": int(row["record_count"]),
                "period_growth_pct": growth_pct,
            }
        )
        prev_val = val
    return rows


def _extra_numeric_metrics(series: pd.Series) -> tuple[float | None, float | None, float | None]:
    num = pd.to_numeric(series, errors="coerce")
    arr = num.to_numpy(dtype=np.float64, copy=False)
    clean = arr[np.isfinite(arr)]
    if len(clean) == 0:
        return None, None, None
    p10 = round(float(np.percentile(clean, 10)), 6)
    p90 = round(float(np.percentile(clean, 90)), 6)
    skew = round(float(pd.Series(clean).skew()), 4) if len(clean) > 2 and np.std(clean) > 0 else 0.0
    return p10, p90, skew


def _compute_correlation_matrix(df: pd.DataFrame, numeric_cols: list[str]) -> dict[str, Any]:
    usable = [c for c in numeric_cols if c in df.columns]
    if len(usable) < 2 or len(df) < 2:
        return {"columns": [], "matrix": []}

    numeric_df = df[usable].apply(pd.to_numeric, errors="coerce")
    corr = numeric_df.corr(method="pearson")
    matrix: list[list[float | None]] = []
    for row_col in usable:
        row_vals: list[float | None] = []
        for col_name in usable:
            val = corr.loc[row_col, col_name]
            row_vals.append(None if pd.isna(val) else round(float(val), 4))
        matrix.append(row_vals)
    return {"columns": usable, "matrix": matrix}
