"""Volume anomaly, schema drift, and distribution drift detection across snapshots."""

from __future__ import annotations

from typing import Any

import numpy as np

from backend.database.models import AnomalyMethod, AnomalySeverity
from backend.ml.scoring import AnomalyFinding, classify_ratio_severity
from backend.profiling.comparison import compare_snapshots


def detect_drift_anomalies(
    baseline_profile: dict[str, Any],
    current_profile: dict[str, Any],
    *,
    baseline_fingerprint: str | None = None,
    current_fingerprint: str | None = None,
    row_change_pct_threshold: float = 25.0,
    missing_delta_pct_threshold: float = 10.0,
    distribution_z_threshold: float = 1.5,
) -> list[AnomalyFinding]:
    """Compare current profile against a baseline snapshot for volume, schema, and distribution drift."""
    findings: list[AnomalyFinding] = []
    diff = compare_snapshots(baseline_profile, current_profile)
    summary = diff["summary"]

    # 1. Schema fingerprint & structural drift (kept distinct from data anomalies)
    if baseline_fingerprint and current_fingerprint and baseline_fingerprint != current_fingerprint:
        if not diff["added_columns"] and not diff["removed_columns"] and not diff["type_changes"]:
            findings.append(
                AnomalyFinding(
                    anomaly_type="schema_drift",
                    method=AnomalyMethod.SCHEMA_CHANGE,
                    column_name=None,
                    row_index=None,
                    observed_value=current_fingerprint[:16],
                    expected_json={"expected_fingerprint": baseline_fingerprint, "observed_fingerprint": current_fingerprint},
                    anomaly_score=1.0,
                    severity=AnomalySeverity.MEDIUM,
                    explanation="Dataset schema fingerprint changed compared to baseline snapshot (e.g., column reordering).",
                    recommended_steps=["Verify column order and ingestion mapping."],
                )
            )

    for col in diff["added_columns"]:
        findings.append(
            AnomalyFinding(
                anomaly_type="schema_drift",
                method=AnomalyMethod.SCHEMA_CHANGE,
                column_name=col,
                row_index=None,
                observed_value="added",
                expected_json={"change": "column_added", "column": col},
                anomaly_score=1.0,
                severity=AnomalySeverity.MEDIUM,
                explanation=f"Schema drift: column '{col}' was added relative to baseline snapshot.",
                recommended_steps=[f"Update downstream schemas, validation rules, and KPI mappings for '{col}'."],
            )
        )

    for col in diff["removed_columns"]:
        findings.append(
            AnomalyFinding(
                anomaly_type="schema_drift",
                method=AnomalyMethod.SCHEMA_CHANGE,
                column_name=col,
                row_index=None,
                observed_value="removed",
                expected_json={"change": "column_removed", "column": col},
                anomaly_score=1.0,
                severity=AnomalySeverity.HIGH,
                explanation=f"Schema drift: expected column '{col}' was removed relative to baseline snapshot.",
                recommended_steps=[f"Verify whether '{col}' was renamed or dropped upstream."],
            )
        )

    for tc in diff["type_changes"]:
        findings.append(
            AnomalyFinding(
                anomaly_type="schema_drift",
                method=AnomalyMethod.SCHEMA_CHANGE,
                column_name=tc["column"],
                row_index=None,
                observed_value=tc["after"],
                expected_json={"change": "type_changed", "expected_type": tc["before"], "observed_type": tc["after"]},
                anomaly_score=1.0,
                severity=AnomalySeverity.HIGH,
                explanation=f"Schema drift: column '{tc['column']}' inferred type changed from '{tc['before']}' to '{tc['after']}'.",
                recommended_steps=[f"Inspect values in '{tc['column']}' for unexpected mixed or corrupted formatting."],
            )
        )

    # 2. Data volume & ingestion anomalies
    row_pct = summary.get("row_count_pct_change")
    if row_pct is not None and abs(float(row_pct)) >= row_change_pct_threshold:
        direction = "dropped" if float(row_pct) < 0 else "spiked"
        sev = classify_ratio_severity(abs(float(row_pct)))
        findings.append(
            AnomalyFinding(
                anomaly_type="volume_anomaly",
                method=AnomalyMethod.ROW_COUNT,
                column_name=None,
                row_index=None,
                observed_value=str(summary["row_count_after"]),
                expected_json={
                    "baseline_row_count": summary["row_count_before"],
                    "observed_row_count": summary["row_count_after"],
                    "pct_change": row_pct,
                },
                anomaly_score=round(abs(float(row_pct)), 4),
                severity=sev,
                explanation=(
                    f"Row count {direction} by {abs(float(row_pct)):.1f}% "
                    f"({summary['row_count_before']} -> {summary['row_count_after']})."
                ),
                recommended_steps=["Verify upstream extraction completeness or duplicate batch ingestion."],
            )
        )

    dup_before = int(summary.get("duplicate_row_count_before", 0))
    dup_after = int(summary.get("duplicate_row_count_after", 0))
    row_after = max(1, int(summary.get("row_count_after", 0)))
    dup_delta_pct = ((dup_after - dup_before) / row_after) * 100.0
    if dup_after > dup_before and dup_delta_pct >= 5.0:
        findings.append(
            AnomalyFinding(
                anomaly_type="volume_anomaly",
                method=AnomalyMethod.ROW_COUNT,
                column_name=None,
                row_index=None,
                observed_value=str(dup_after),
                expected_json={
                    "variant": "duplicate_spike",
                    "baseline_duplicates": dup_before,
                    "observed_duplicates": dup_after,
                    "delta_pct_of_rows": round(dup_delta_pct, 2),
                },
                anomaly_score=round(dup_delta_pct, 4),
                severity=classify_ratio_severity(dup_delta_pct * 2.0),
                explanation=f"Duplicate row count increased from {dup_before} to {dup_after} ({dup_delta_pct:.1f}% of rows).",
                recommended_steps=["Check ingestion idempotency and source primary keys for duplicate replay."],
            )
        )

    # 3. Missing-value spikes & nullability changes
    for mc in diff["missing_changes"]:
        delta_pct = float(mc["missing_pct_delta"])
        if delta_pct >= missing_delta_pct_threshold:
            was_non_null = int(mc["missing_count_before"]) == 0
            findings.append(
                AnomalyFinding(
                    anomaly_type="schema_drift" if was_non_null else "volume_anomaly",
                    method=AnomalyMethod.MISSING_SPIKE,
                    column_name=mc["column"],
                    row_index=None,
                    observed_value=f"{mc['missing_pct_after']}%",
                    expected_json={
                        "baseline_missing_pct": mc["missing_pct_before"],
                        "observed_missing_pct": mc["missing_pct_after"],
                        "delta_pct": delta_pct,
                        "nullability_changed": was_non_null,
                    },
                    anomaly_score=round(delta_pct, 4),
                    severity=classify_ratio_severity(delta_pct),
                    explanation=(
                        f"Missing values in '{mc['column']}' jumped from {mc['missing_pct_before']}% "
                        f"to {mc['missing_pct_after']}% (+{delta_pct:.1f} pp)."
                    ),
                    recommended_steps=[f"Audit upstream field mapping for '{mc['column']}'."],
                )
            )

    # 4. Cardinality & distribution drift
    base_cols = {c["name"]: c for c in baseline_profile.get("columns", [])}
    curr_cols = {c["name"]: c for c in current_profile.get("columns", [])}

    for dc in diff["distribution_changes"]:
        col = dc["column"]
        if dc["kind"] == "numeric":
            std_b = dc.get("std_before") or 0.0
            mean_delta = abs(float(dc["mean_delta"]))
            z_shift = (mean_delta / float(std_b)) if float(std_b) > 0 else 0.0
            psi = _histogram_psi(base_cols.get(col, {}), curr_cols.get(col, {}))

            if z_shift >= distribution_z_threshold or (psi is not None and psi >= 0.25):
                sev = AnomalySeverity.HIGH if (z_shift >= 3.0 or (psi or 0.0) >= 0.5) else AnomalySeverity.MEDIUM
                findings.append(
                    AnomalyFinding(
                        anomaly_type="distribution_drift",
                        method=AnomalyMethod.DISTRIBUTION_SHIFT,
                        column_name=col,
                        row_index=None,
                        observed_value=f"mean={dc['mean_after']}",
                        expected_json={
                            "mean_before": dc["mean_before"],
                            "mean_after": dc["mean_after"],
                            "std_before": std_b,
                            "standardized_shift": round(z_shift, 4),
                            "psi": psi,
                        },
                        anomaly_score=round(max(z_shift, psi or 0.0), 4),
                        severity=sev,
                        explanation=(
                            f"Numeric distribution shift in '{col}': mean moved from {dc['mean_before']:.4g} "
                            f"to {dc['mean_after']:.4g}" + (f" (PSI={psi:.2f})." if psi is not None else ".")
                        ),
                        recommended_steps=[f"Compare quantiles of '{col}' between baseline and current versions."],
                    )
                )

        elif dc["kind"] == "categorical":
            new_cats = dc.get("new_categories", [])
            if new_cats:
                findings.append(
                    AnomalyFinding(
                        anomaly_type="distribution_drift",
                        method=AnomalyMethod.NEW_CATEGORY,
                        column_name=col,
                        row_index=None,
                        observed_value=", ".join(new_cats[:5]),
                        expected_json={"new_categories": new_cats[:20], "max_share_pct_shift": dc.get("max_share_pct_shift")},
                        anomaly_score=float(len(new_cats)),
                        severity=AnomalySeverity.MEDIUM if len(new_cats) >= 3 else AnomalySeverity.LOW,
                        explanation=f"New unexpected category value(s) detected in '{col}': {', '.join(new_cats[:5])}.",
                        recommended_steps=[f"Verify whether new values in '{col}' should be added to allowed category sets."],
                    )
                )

            u_before = int(dc.get("unique_count_before", 0))
            u_after = int(dc.get("unique_count_after", 0))
            if u_before > 0 and abs(u_after - u_before) / u_before >= 0.5 and abs(u_after - u_before) >= 5:
                pct_u = ((u_after - u_before) / u_before) * 100.0
                findings.append(
                    AnomalyFinding(
                        anomaly_type="schema_drift",
                        method=AnomalyMethod.DISTRIBUTION_SHIFT,
                        column_name=col,
                        row_index=None,
                        observed_value=str(u_after),
                        expected_json={"unique_before": u_before, "unique_after": u_after, "pct_change": round(pct_u, 2)},
                        anomaly_score=round(abs(pct_u), 4),
                        severity=AnomalySeverity.MEDIUM,
                        explanation=f"Cardinality change in '{col}': unique values shifted from {u_before} to {u_after} ({pct_u:+.1f}%).",
                        recommended_steps=[f"Inspect '{col}' for unstandardized labels or truncated values."],
                    )
                )

    return findings


def _histogram_psi(base_col: dict[str, Any], curr_col: dict[str, Any]) -> float | None:
    b_num = base_col.get("numeric") or {}
    c_num = curr_col.get("numeric") or {}
    b_hist = b_num.get("histogram") or {}
    c_hist = c_num.get("histogram") or {}
    b_counts = b_hist.get("counts") or []
    c_counts = c_hist.get("counts") or []
    if not b_counts or len(b_counts) != len(c_counts):
        return None
    b_arr = np.array(b_counts, dtype=np.float64)
    c_arr = np.array(c_counts, dtype=np.float64)
    if b_arr.sum() == 0 or c_arr.sum() == 0:
        return None
    b_pct = np.clip(b_arr / b_arr.sum(), 1e-4, 1.0)
    c_pct = np.clip(c_arr / c_arr.sum(), 1e-4, 1.0)
    psi = float(np.sum((c_pct - b_pct) * np.log(c_pct / b_pct)))
    return round(psi, 4)
