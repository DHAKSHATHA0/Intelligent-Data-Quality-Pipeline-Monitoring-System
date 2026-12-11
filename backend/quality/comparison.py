"""Compare two historical validation runs for quality score and rule-outcome deltas."""

from __future__ import annotations

from typing import Any


def compare_validation_runs(
    baseline_summary: dict[str, Any],
    baseline_results: list[dict[str, Any]],
    current_summary: dict[str, Any],
    current_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare baseline (older) and current (newer) validation runs."""
    score_before = baseline_summary.get("quality_score")
    score_after = current_summary.get("quality_score")
    score_delta = (
        round(float(score_after) - float(score_before), 2)
        if score_before is not None and score_after is not None
        else None
    )

    base_dims = baseline_summary.get("dimension_scores", {})
    curr_dims = current_summary.get("dimension_scores", {})
    all_dims = sorted(set(base_dims) | set(curr_dims))
    dimension_deltas: list[dict[str, Any]] = []
    for dim in all_dims:
        b_score = (base_dims.get(dim) or {}).get("score")
        c_score = (curr_dims.get(dim) or {}).get("score")
        delta = (
            round(float(c_score) - float(b_score), 2)
            if b_score is not None and c_score is not None
            else None
        )
        dimension_deltas.append(
            {
                "dimension": dim,
                "score_before": b_score,
                "score_after": c_score,
                "score_delta": delta,
            }
        )

    base_by_name = {item["rule_name"]: item for item in baseline_results}
    curr_by_name = {item["rule_name"]: item for item in current_results}

    newly_failing_rules: list[dict[str, Any]] = []
    resolved_failures: list[dict[str, Any]] = []
    failure_count_changes: list[dict[str, Any]] = []

    failing_statuses = {"failed", "warning"}
    for name in sorted(set(base_by_name) | set(curr_by_name)):
        b = base_by_name.get(name)
        c = curr_by_name.get(name)
        b_status = b["status"] if b else None
        c_status = c["status"] if c else None
        b_fail = int(b["failed_row_count"]) if b else 0
        c_fail = int(c["failed_row_count"]) if c else 0

        if c_status in failing_statuses and b_status not in failing_statuses:
            newly_failing_rules.append(
                {
                    "rule_name": name,
                    "previous_status": b_status or "not_present",
                    "current_status": c_status,
                    "failed_row_count": c_fail,
                }
            )
        elif b_status in failing_statuses and c_status == "passed":
            resolved_failures.append(
                {
                    "rule_name": name,
                    "previous_status": b_status,
                    "previous_failed_rows": b_fail,
                }
            )

        if b is not None and c is not None and (b_fail != c_fail or b_status != c_status):
            failure_count_changes.append(
                {
                    "rule_name": name,
                    "status_before": b_status,
                    "status_after": c_status,
                    "failed_rows_before": b_fail,
                    "failed_rows_after": c_fail,
                    "failed_rows_delta": c_fail - b_fail,
                }
            )

    return {
        "quality_score_before": score_before,
        "quality_score_after": score_after,
        "quality_score_delta": score_delta,
        "has_critical_before": bool(baseline_summary.get("has_critical_failure", False)),
        "has_critical_after": bool(current_summary.get("has_critical_failure", False)),
        "dimension_deltas": dimension_deltas,
        "newly_failing_rules": newly_failing_rules,
        "resolved_failures": resolved_failures,
        "failure_count_changes": failure_count_changes,
    }
