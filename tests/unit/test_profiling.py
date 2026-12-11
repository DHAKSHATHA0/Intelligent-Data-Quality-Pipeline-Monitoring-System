"""Unit tests for DataProfiler statistics, edge cases, and snapshot comparison."""

from __future__ import annotations

import numpy as np
import pandas as pd

from backend.profiling.comparison import compare_snapshots
from backend.profiling.profiler import DataProfiler


def test_profiler_numeric_categorical_dates_outliers_and_flags() -> None:
    rows = []
    for i in range(60):
        rows.append(
            {
                "id": f"ID-{i:04d}",
                "amount": 100.0 + (i % 5) * 10.0 if i < 59 else 5000.0,
                "category": "Electronics" if i % 2 == 0 else "Home",
                "constant_col": "FIXED",
                "empty_col": None,
                "order_date": f"2026-01-{(i % 28) + 1:02d}",
                "flag": i % 2 == 0,
            }
        )
    # Add an exact duplicate row
    rows.append(dict(rows[0]))
    df = pd.DataFrame(rows)

    profile = DataProfiler().profile_dataframe(df)
    ds = profile["dataset"]
    assert ds["row_count"] == 61
    assert ds["column_count"] == 7
    assert ds["duplicate_row_count"] == 1
    assert ds["memory_usage_bytes"] > 0
    assert ds["empty_column_count"] == 1
    assert ds["constant_column_count"] == 1
    assert ds["high_cardinality_column_count"] >= 1

    by_name = {col["name"]: col for col in profile["columns"]}
    assert by_name["id"]["is_high_cardinality"] is True
    assert by_name["constant_col"]["is_constant"] is True
    assert by_name["empty_col"]["is_empty"] is True
    assert by_name["empty_col"]["missing_count"] == 61
    assert by_name["empty_col"]["missing_pct"] == 100.0

    amount_num = by_name["amount"]["numeric"]
    assert amount_num is not None
    assert amount_num["max"] == 5000.0
    assert amount_num["has_outliers"] is True
    assert amount_num["outlier_count"] == 1
    assert len(amount_num["histogram"]["counts"]) >= 1

    cat = by_name["category"]["categorical"]
    assert cat is not None
    assert len(cat["top_values"]) == 2

    dt = by_name["order_date"]["date_range"]
    assert dt is not None
    assert dt["min_date"].startswith("2026-01-01")
    assert dt["max_date"].startswith("2026-01-28")
    assert dt["span_days"] == 27.0

    assert by_name["flag"]["inferred_type"] == "boolean"
    assert by_name["flag"]["numeric"] is None


def test_profiler_handles_mixed_types_infinities_and_empty_dataframes() -> None:
    mixed_df = pd.DataFrame(
        {
            "mixed_str_num": ["10", "20", "N/A", None],
            "mixed_obj": [1, "two", 3, "four"],
            "with_inf": [1.0, np.inf, 3.0, 4.0],
        }
    )
    profile = DataProfiler().profile_dataframe(mixed_df)
    by_name = {col["name"]: col for col in profile["columns"]}
    assert by_name["mixed_str_num"]["is_mixed"] is True
    assert by_name["mixed_str_num"]["inferred_type"] == "mixed"
    assert by_name["mixed_str_num"]["numeric"]["count"] == 2
    assert by_name["mixed_obj"]["is_mixed"] is True
    assert by_name["with_inf"]["numeric"]["infinite_count"] == 1
    assert by_name["with_inf"]["numeric"]["count"] == 3

    empty_df = pd.DataFrame({"a": pd.Series(dtype="float64"), "b": pd.Series(dtype="object")})
    empty_profile = DataProfiler().profile_dataframe(empty_df)
    assert empty_profile["dataset"]["row_count"] == 0
    assert empty_profile["dataset"]["duplicate_row_count"] == 0
    assert empty_profile["dataset"]["total_missing_pct"] == 0.0
    assert all(col["is_empty"] is True for col in empty_profile["columns"])

    zero_col_profile = DataProfiler().profile_dataframe(pd.DataFrame())
    assert zero_col_profile["dataset"]["row_count"] == 0
    assert zero_col_profile["dataset"]["column_count"] == 0


def test_compare_snapshots_detects_schema_missing_and_distribution_changes() -> None:
    baseline_df = pd.DataFrame(
        {
            "price": [10.0, 20.0, 30.0],
            "region": ["North", "North", "South"],
            "code": ["1", "2", "3"],
            "legacy_col": ["x", "y", "z"],
        }
    )
    current_df = pd.DataFrame(
        {
            "price": [100.0, 200.0, None, 400.0],
            "region": ["North", "East", "East", "East"],
            "code": ["1", "2", "bad", "4"],
            "new_col": [1, 2, 3, 4],
        }
    )

    profiler = DataProfiler()
    base_prof = profiler.profile_dataframe(baseline_df)
    curr_prof = profiler.profile_dataframe(current_df)
    diff = compare_snapshots(base_prof, curr_prof)

    assert diff["summary"]["row_count_before"] == 3
    assert diff["summary"]["row_count_after"] == 4
    assert diff["summary"]["row_count_delta"] == 1
    assert diff["added_columns"] == ["new_col"]
    assert diff["removed_columns"] == ["legacy_col"]
    assert {"column": "code", "before": "integer", "after": "mixed"} in diff["type_changes"]

    missing_by_col = {item["column"]: item for item in diff["missing_changes"]}
    assert missing_by_col["price"]["missing_count_delta"] == 1
    assert missing_by_col["price"]["missing_pct_delta"] == 25.0

    dist_by_col = {item["column"]: item for item in diff["distribution_changes"]}
    assert dist_by_col["price"]["kind"] == "numeric"
    assert dist_by_col["price"]["mean_delta"] > 0
    assert dist_by_col["region"]["kind"] == "categorical"
    assert "East" in dist_by_col["region"]["new_categories"]
    assert "South" in dist_by_col["region"]["dropped_categories"]
