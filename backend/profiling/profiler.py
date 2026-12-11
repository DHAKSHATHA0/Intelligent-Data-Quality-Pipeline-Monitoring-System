"""Reusable Pandas/NumPy data profiler operating without extra DataFrame copies."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd


class DataProfiler:
    """Calculate dataset-level and column-level statistics safely for mixed data."""

    def __init__(
        self,
        *,
        high_cardinality_ratio: float = 0.9,
        high_cardinality_min_unique: int = 50,
        max_categories: int = 20,
        histogram_bins: int = 20,
    ) -> None:
        self.high_cardinality_ratio = high_cardinality_ratio
        self.high_cardinality_min_unique = high_cardinality_min_unique
        self.max_categories = max_categories
        self.histogram_bins = histogram_bins

    def profile_dataframe(self, df: pd.DataFrame) -> dict[str, Any]:
        """Profile `df` in read-only fashion without copying the full DataFrame."""
        row_count = int(len(df))
        column_count = int(len(df.columns))
        memory_usage_bytes = int(df.memory_usage(deep=True).sum()) if column_count > 0 else 0
        duplicate_row_count = _safe_duplicate_count(df) if row_count > 0 and column_count > 0 else 0
        duplicate_row_pct = round((duplicate_row_count / row_count) * 100.0, 2) if row_count > 0 else 0.0

        columns_profile: list[dict[str, Any]] = []
        total_missing_cells = 0
        empty_column_count = 0
        constant_column_count = 0
        high_cardinality_column_count = 0
        mixed_column_count = 0

        for idx in range(column_count):
            col_name = str(df.columns[idx])
            series = df.iloc[:, idx]
            col_profile = self._profile_column(idx, col_name, series, row_count)
            columns_profile.append(col_profile)
            total_missing_cells += col_profile["missing_count"]
            if col_profile["is_empty"]:
                empty_column_count += 1
            if col_profile["is_constant"]:
                constant_column_count += 1
            if col_profile["is_high_cardinality"]:
                high_cardinality_column_count += 1
            if col_profile["is_mixed"]:
                mixed_column_count += 1

        total_cells = row_count * column_count
        total_missing_pct = round((total_missing_cells / total_cells) * 100.0, 2) if total_cells > 0 else 0.0

        return {
            "profile_version": 1,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "dataset": {
                "row_count": row_count,
                "column_count": column_count,
                "memory_usage_bytes": memory_usage_bytes,
                "duplicate_row_count": duplicate_row_count,
                "duplicate_row_pct": duplicate_row_pct,
                "total_missing_cells": total_missing_cells,
                "total_missing_pct": total_missing_pct,
                "empty_column_count": empty_column_count,
                "constant_column_count": constant_column_count,
                "high_cardinality_column_count": high_cardinality_column_count,
                "mixed_column_count": mixed_column_count,
            },
            "columns": columns_profile,
        }

    def _profile_column(
        self,
        position: int,
        name: str,
        series: pd.Series,
        row_count: int,
    ) -> dict[str, Any]:
        original_dtype = str(series.dtype)
        missing_count = int(series.isna().sum())
        non_null_count = max(0, row_count - missing_count)
        missing_pct = round((missing_count / row_count) * 100.0, 2) if row_count > 0 else 0.0

        non_null = series.dropna()
        unique_count = _safe_nunique(non_null) if non_null_count > 0 else 0
        distinct_pct = round((unique_count / non_null_count) * 100.0, 2) if non_null_count > 0 else 0.0

        is_empty = non_null_count == 0
        is_constant = non_null_count > 0 and unique_count == 1
        is_high_cardinality = (
            non_null_count >= self.high_cardinality_min_unique
            and (unique_count / non_null_count) >= self.high_cardinality_ratio
        ) or (unique_count >= 100 and distinct_pct >= 90.0)

        inferred_type, is_mixed, numeric_series, datetime_series = _classify_series(
            series,
            non_null,
            is_empty=is_empty,
            is_high_cardinality=is_high_cardinality,
        )

        profile: dict[str, Any] = {
            "position": position,
            "name": name,
            "original_dtype": original_dtype,
            "inferred_type": inferred_type,
            "row_count": row_count,
            "non_null_count": non_null_count,
            "missing_count": missing_count,
            "missing_pct": missing_pct,
            "unique_count": unique_count,
            "distinct_pct": distinct_pct,
            "is_empty": is_empty,
            "is_constant": is_constant,
            "is_high_cardinality": is_high_cardinality,
            "is_mixed": is_mixed,
        }

        if numeric_series is not None and len(numeric_series) > 0:
            profile["numeric"] = _numeric_stats(numeric_series, bins=self.histogram_bins)
        else:
            profile["numeric"] = None

        if datetime_series is not None and len(datetime_series) > 0:
            profile["date_range"] = _date_range_stats(datetime_series, non_null_count=non_null_count)
        else:
            profile["date_range"] = None

        if non_null_count > 0 and inferred_type in {"categorical", "text", "boolean", "mixed"}:
            profile["categorical"] = _categorical_stats(
                non_null,
                non_null_count=non_null_count,
                max_categories=self.max_categories,
            )
        else:
            profile["categorical"] = None

        return profile


def _safe_duplicate_count(df: pd.DataFrame) -> int:
    try:
        return int(df.duplicated().sum())
    except TypeError:
        hashed = df.apply(lambda col: col.map(lambda v: str(v) if isinstance(v, (dict, list, set)) else v))
        return int(hashed.duplicated().sum())


def _safe_nunique(non_null: pd.Series) -> int:
    try:
        return int(non_null.nunique(dropna=True))
    except TypeError:
        return int(non_null.astype(str).nunique(dropna=True))


def _classify_series(
    series: pd.Series,
    non_null: pd.Series,
    *,
    is_empty: bool,
    is_high_cardinality: bool,
) -> tuple[str, bool, pd.Series | None, pd.Series | None]:
    if is_empty:
        return "empty", False, None, None

    if pd.api.types.is_bool_dtype(series):
        return "boolean", False, None, None

    if pd.api.types.is_integer_dtype(series):
        return "integer", False, non_null.astype(np.float64), None

    if pd.api.types.is_float_dtype(series):
        return "float", False, non_null.astype(np.float64), None

    if pd.api.types.is_datetime64_any_dtype(series):
        return "datetime", False, None, non_null

    # Object / string / mixed dtype inspection
    sample = non_null.head(500)
    if sample.map(lambda v: isinstance(v, bool)).all():
        return "boolean", False, None, None

    # Check heterogeneous Python types in object columns (e.g. int + str)
    py_types = {type(v) for v in sample}
    has_heterogeneous_types = False
    if len(py_types) > 1:
        # int + float together are compatible numeric types; anything else is mixed
        if not py_types.issubset({int, float, np.integer, np.floating}):
            has_heterogeneous_types = True

    as_str = non_null.astype(str).str.strip()
    lowered_sample = sample.astype(str).str.strip().str.lower()
    if not has_heterogeneous_types and lowered_sample.isin({"true", "false"}).all():
        return "boolean", False, None, None

    # Numeric coercion across non-null values (excluding booleans)
    if not sample.map(lambda v: isinstance(v, bool)).any():
        numeric_coerced = pd.to_numeric(as_str, errors="coerce")
        numeric_valid = int(numeric_coerced.notna().sum())
        if numeric_valid == len(non_null):
            finite = numeric_coerced[np.isfinite(numeric_coerced)]
            if len(finite) > 0 and (finite % 1 == 0).all():
                return "integer", False, numeric_coerced, None
            return "float", False, numeric_coerced, None
        if 0 < numeric_valid < len(non_null):
            # Mix of numeric values and non-numeric strings (e.g. "100", "N/A")
            valid_only = numeric_coerced.dropna()
            return "mixed", True, valid_only if len(valid_only) > 0 else None, None

    # Datetime coercion check (skip pure integers which were already caught above)
    dt_coerced = pd.to_datetime(as_str, errors="coerce", format="mixed")
    dt_valid = int(dt_coerced.notna().sum())
    if dt_valid == len(non_null):
        return "datetime", False, None, dt_coerced
    if dt_valid > 0 and (dt_valid / len(non_null)) >= 0.8:
        return "mixed", True, None, dt_coerced.dropna()

    if has_heterogeneous_types:
        return "mixed", True, None, None

    return ("text" if is_high_cardinality else "categorical"), False, None, None


def _numeric_stats(numeric_series: pd.Series, *, bins: int) -> dict[str, Any]:
    arr = numeric_series.to_numpy(dtype=np.float64, copy=False)
    finite_mask = np.isfinite(arr)
    infinite_count = int((~finite_mask).sum())
    clean = arr[finite_mask]

    if len(clean) == 0:
        return {
            "count": 0,
            "infinite_count": infinite_count,
            "min": None,
            "max": None,
            "mean": None,
            "median": None,
            "std": None,
            "q25": None,
            "q50": None,
            "q75": None,
            "iqr": None,
            "lower_fence": None,
            "upper_fence": None,
            "outlier_count": 0,
            "outlier_pct": 0.0,
            "has_outliers": False,
            "histogram": {"bins": [], "counts": []},
        }

    q25, q50, q75 = np.percentile(clean, [25, 50, 75])
    iqr = float(q75 - q25)
    lower_fence = float(q25 - 1.5 * iqr)
    upper_fence = float(q75 + 1.5 * iqr)
    outlier_count = int(np.sum((clean < lower_fence) | (clean > upper_fence)))
    outlier_pct = round((outlier_count / len(clean)) * 100.0, 2)

    min_val = float(np.min(clean))
    max_val = float(np.max(clean))
    std_val = float(np.std(clean, ddof=1)) if len(clean) > 1 else 0.0

    bin_count = 1 if min_val == max_val else min(bins, max(1, int(np.sqrt(len(clean)))))
    counts, edges = np.histogram(clean, bins=bin_count)

    return {
        "count": int(len(clean)),
        "infinite_count": infinite_count,
        "min": round(min_val, 6),
        "max": round(max_val, 6),
        "mean": round(float(np.mean(clean)), 6),
        "median": round(float(q50), 6),
        "std": round(std_val, 6),
        "q25": round(float(q25), 6),
        "q50": round(float(q50), 6),
        "q75": round(float(q75), 6),
        "iqr": round(iqr, 6),
        "lower_fence": round(lower_fence, 6),
        "upper_fence": round(upper_fence, 6),
        "outlier_count": outlier_count,
        "outlier_pct": outlier_pct,
        "has_outliers": outlier_count > 0,
        "histogram": {
            "bins": [round(float(edge), 6) for edge in edges.tolist()],
            "counts": [int(c) for c in counts.tolist()],
        },
    }


def _date_range_stats(datetime_series: pd.Series, *, non_null_count: int) -> dict[str, Any]:
    clean = pd.to_datetime(datetime_series, errors="coerce").dropna()
    if len(clean) == 0:
        return {"min_date": None, "max_date": None, "span_days": None, "valid_count": 0, "invalid_count": non_null_count}
    min_dt = clean.min()
    max_dt = clean.max()
    span_days = round((max_dt - min_dt).total_seconds() / 86400.0, 2)
    return {
        "min_date": min_dt.isoformat(),
        "max_date": max_dt.isoformat(),
        "span_days": span_days,
        "valid_count": int(len(clean)),
        "invalid_count": max(0, non_null_count - int(len(clean))),
    }


def _categorical_stats(
    non_null: pd.Series,
    *,
    non_null_count: int,
    max_categories: int,
) -> dict[str, Any]:
    counts = non_null.astype(str).value_counts()
    top = counts.head(max_categories)
    top_values = [
        {
            "value": str(val),
            "count": int(cnt),
            "pct": round((int(cnt) / non_null_count) * 100.0, 2),
        }
        for val, cnt in top.items()
    ]
    shown_count = sum(item["count"] for item in top_values)
    return {
        "top_values": top_values,
        "other_count": max(0, non_null_count - shown_count),
    }
