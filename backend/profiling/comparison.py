"""Compare two historical profiling snapshots for structural and distribution changes."""

from __future__ import annotations

from typing import Any


def compare_snapshots(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare `baseline` (older) and `current` (newer) `profile_json` payloads."""
    base_ds = baseline.get("dataset", {})
    curr_ds = current.get("dataset", {})

    row_before = int(base_ds.get("row_count", 0))
    row_after = int(curr_ds.get("row_count", 0))
    row_delta = row_after - row_before
    row_pct_change = round((row_delta / row_before) * 100.0, 2) if row_before > 0 else None

    col_before = int(base_ds.get("column_count", 0))
    col_after = int(curr_ds.get("column_count", 0))

    dup_before = int(base_ds.get("duplicate_row_count", 0))
    dup_after = int(curr_ds.get("duplicate_row_count", 0))

    mem_before = int(base_ds.get("memory_usage_bytes", 0))
    mem_after = int(curr_ds.get("memory_usage_bytes", 0))

    base_cols = {col["name"]: col for col in baseline.get("columns", [])}
    curr_cols = {col["name"]: col for col in current.get("columns", [])}

    base_order = [col["name"] for col in baseline.get("columns", [])]
    curr_order = [col["name"] for col in current.get("columns", [])]

    added_columns = [name for name in curr_order if name not in base_cols]
    removed_columns = [name for name in base_order if name not in curr_cols]
    common_columns = [name for name in curr_order if name in base_cols]

    type_changes: list[dict[str, str]] = []
    missing_changes: list[dict[str, Any]] = []
    distribution_changes: list[dict[str, Any]] = []

    for name in common_columns:
        b = base_cols[name]
        c = curr_cols[name]

        if b.get("inferred_type") != c.get("inferred_type"):
            type_changes.append(
                {
                    "column": name,
                    "before": str(b.get("inferred_type")),
                    "after": str(c.get("inferred_type")),
                }
            )

        miss_before = int(b.get("missing_count", 0))
        miss_after = int(c.get("missing_count", 0))
        miss_pct_before = float(b.get("missing_pct", 0.0))
        miss_pct_after = float(c.get("missing_pct", 0.0))
        missing_changes.append(
            {
                "column": name,
                "missing_count_before": miss_before,
                "missing_count_after": miss_after,
                "missing_count_delta": miss_after - miss_before,
                "missing_pct_before": miss_pct_before,
                "missing_pct_after": miss_pct_after,
                "missing_pct_delta": round(miss_pct_after - miss_pct_before, 2),
            }
        )

        dist_diff = _column_distribution_diff(name, b, c)
        if dist_diff is not None:
            distribution_changes.append(dist_diff)

    return {
        "summary": {
            "row_count_before": row_before,
            "row_count_after": row_after,
            "row_count_delta": row_delta,
            "row_count_pct_change": row_pct_change,
            "column_count_before": col_before,
            "column_count_after": col_after,
            "column_count_delta": col_after - col_before,
            "duplicate_row_count_before": dup_before,
            "duplicate_row_count_after": dup_after,
            "duplicate_row_delta": dup_after - dup_before,
            "memory_usage_bytes_delta": mem_after - mem_before,
        },
        "added_columns": added_columns,
        "removed_columns": removed_columns,
        "common_columns": common_columns,
        "type_changes": type_changes,
        "missing_changes": missing_changes,
        "distribution_changes": distribution_changes,
    }


def _column_distribution_diff(
    column: str,
    baseline_col: dict[str, Any],
    current_col: dict[str, Any],
) -> dict[str, Any] | None:
    b_num = baseline_col.get("numeric")
    c_num = current_col.get("numeric")
    if b_num and c_num and b_num.get("mean") is not None and c_num.get("mean") is not None:
        mean_before = float(b_num["mean"])
        mean_after = float(c_num["mean"])
        median_before = float(b_num["median"])
        median_after = float(c_num["median"])
        return {
            "column": column,
            "kind": "numeric",
            "mean_before": mean_before,
            "mean_after": mean_after,
            "mean_delta": round(mean_after - mean_before, 6),
            "median_before": median_before,
            "median_after": median_after,
            "median_delta": round(median_after - median_before, 6),
            "std_before": b_num.get("std"),
            "std_after": c_num.get("std"),
            "min_before": b_num.get("min"),
            "min_after": c_num.get("min"),
            "max_before": b_num.get("max"),
            "max_after": c_num.get("max"),
            "outlier_count_delta": int(c_num.get("outlier_count", 0)) - int(b_num.get("outlier_count", 0)),
        }

    b_cat = baseline_col.get("categorical")
    c_cat = current_col.get("categorical")
    if b_cat and c_cat:
        b_shares = {item["value"]: float(item["pct"]) for item in b_cat.get("top_values", [])}
        c_shares = {item["value"]: float(item["pct"]) for item in c_cat.get("top_values", [])}
        all_vals = set(b_shares) | set(c_shares)
        new_categories = sorted(val for val in c_shares if val not in b_shares)
        dropped_categories = sorted(val for val in b_shares if val not in c_shares)
        max_pct_shift = max((abs(c_shares.get(v, 0.0) - b_shares.get(v, 0.0)) for v in all_vals), default=0.0)
        return {
            "column": column,
            "kind": "categorical",
            "unique_count_before": int(baseline_col.get("unique_count", 0)),
            "unique_count_after": int(current_col.get("unique_count", 0)),
            "new_categories": new_categories,
            "dropped_categories": dropped_categories,
            "max_share_pct_shift": round(max_pct_shift, 2),
        }

    return None
