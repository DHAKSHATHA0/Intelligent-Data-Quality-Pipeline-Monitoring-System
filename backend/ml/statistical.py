"""Statistical anomaly detection: Z-score, Modified Z-score (MAD), and IQR."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from backend.database.models import AnomalyMethod, AnomalySeverity
from backend.ml.scoring import (
    AnomalyFinding,
    classify_iqr_severity,
    classify_zscore_severity,
)

MAX_ROW_FINDINGS_PER_COLUMN = 15


def detect_zscore_anomalies(
    df: pd.DataFrame,
    *,
    columns: list[str] | None = None,
    threshold: float = 3.0,
    min_observations: int = 5,
) -> tuple[list[AnomalyFinding], list[dict[str, str]]]:
    """Detect column- and row-level outliers via standard Z-score."""
    findings: list[AnomalyFinding] = []
    skipped: list[dict[str, str]] = []

    for col in _usable_numeric_columns(df, columns, skipped):
        finite_vals, finite_idx, inf_findings = _extract_finite(df[col], col, AnomalyMethod.ZSCORE)
        findings.extend(inf_findings)
        if len(finite_vals) < min_observations:
            skipped.append({"column": col, "method": "zscore", "reason": f"Fewer than {min_observations} finite values."})
            continue

        std = float(np.std(finite_vals, ddof=1))
        if std == 0.0 or not np.isfinite(std):
            skipped.append({"column": col, "method": "zscore", "reason": "Constant column (zero standard deviation)."})
            continue

        mean = float(np.mean(finite_vals))
        skew = _safe_skew(finite_vals)
        skewed = abs(skew) > 1.2
        z_scores = (finite_vals - mean) / std
        abs_z = np.abs(z_scores)
        mask = abs_z > threshold

        if not np.any(mask):
            continue

        flagged_positions = np.where(mask)[0]
        # Rank most extreme first
        ordered = flagged_positions[np.argsort(-abs_z[flagged_positions])]
        expected_range = [round(mean - threshold * std, 4), round(mean + threshold * std, 4)]

        for pos in ordered[:MAX_ROW_FINDINGS_PER_COLUMN]:
            val = float(finite_vals[pos])
            z_val = float(z_scores[pos])
            sev = classify_zscore_severity(abs(z_val), threshold, skewed=skewed)
            row_idx = _to_row_index(finite_idx[pos])
            skew_note = " (distribution is skewed; verify domain context before treating as error)" if skewed else ""
            findings.append(
                AnomalyFinding(
                    anomaly_type="statistical_outlier",
                    method=AnomalyMethod.ZSCORE,
                    column_name=col,
                    row_index=row_idx,
                    observed_value=f"{val:.6g}",
                    expected_json={
                        "variant": "zscore",
                        "row_index": row_idx,
                        "mean": round(mean, 6),
                        "std": round(std, 6),
                        "threshold": threshold,
                        "expected_range": expected_range,
                        "skewness": round(skew, 3),
                        "total_flagged_in_column": int(len(ordered)),
                    },
                    anomaly_score=round(abs(z_val), 6),
                    severity=sev,
                    explanation=(
                        f"Row {row_idx} in '{col}' has value {val:.6g} (z={z_val:.2f}, threshold=±{threshold}){skew_note}."
                    ),
                    recommended_steps=[
                        f"Inspect row {row_idx} in '{col}' against source records.",
                        "Verify whether extreme value represents a valid tail observation or entry error.",
                    ],
                )
            )
    return findings, skipped


def detect_modified_zscore_anomalies(
    df: pd.DataFrame,
    *,
    columns: list[str] | None = None,
    threshold: float = 3.5,
    min_observations: int = 5,
) -> tuple[list[AnomalyFinding], list[dict[str, str]]]:
    """Detect outliers using MAD-based Modified Z-score (robust to skew and extreme outliers)."""
    findings: list[AnomalyFinding] = []
    skipped: list[dict[str, str]] = []

    for col in _usable_numeric_columns(df, columns, skipped):
        finite_vals, finite_idx, _ = _extract_finite(df[col], col, AnomalyMethod.ZSCORE)
        if len(finite_vals) < min_observations:
            skipped.append({"column": col, "method": "modified_zscore", "reason": f"Fewer than {min_observations} finite values."})
            continue

        median = float(np.median(finite_vals))
        abs_dev = np.abs(finite_vals - median)
        mad = float(np.median(abs_dev))
        if mad == 0.0:
            skipped.append({"column": col, "method": "modified_zscore", "reason": "Zero MAD (>= 50% identical values)."})
            continue

        mod_z = 0.6745 * (finite_vals - median) / mad
        abs_mz = np.abs(mod_z)
        mask = abs_mz > threshold
        if not np.any(mask):
            continue

        flagged_positions = np.where(mask)[0]
        ordered = flagged_positions[np.argsort(-abs_mz[flagged_positions])]
        half_band = threshold * mad / 0.6745
        expected_range = [round(median - half_band, 4), round(median + half_band, 4)]

        for pos in ordered[:MAX_ROW_FINDINGS_PER_COLUMN]:
            val = float(finite_vals[pos])
            mz = float(mod_z[pos])
            sev = classify_zscore_severity(abs(mz), threshold, skewed=False)
            row_idx = _to_row_index(finite_idx[pos])
            findings.append(
                AnomalyFinding(
                    anomaly_type="statistical_outlier",
                    method=AnomalyMethod.ZSCORE,
                    column_name=col,
                    row_index=row_idx,
                    observed_value=f"{val:.6g}",
                    expected_json={
                        "variant": "modified_zscore_mad",
                        "row_index": row_idx,
                        "median": round(median, 6),
                        "mad": round(mad, 6),
                        "threshold": threshold,
                        "expected_range": expected_range,
                        "total_flagged_in_column": int(len(ordered)),
                    },
                    anomaly_score=round(abs(mz), 6),
                    severity=sev,
                    explanation=(
                        f"Row {row_idx} in '{col}' has value {val:.6g} (modified z={mz:.2f}, median={median:.4g}, MAD={mad:.4g})."
                    ),
                    recommended_steps=[
                        f"Review row {row_idx} in '{col}' against expected operational bounds.",
                    ],
                )
            )
    return findings, skipped


def detect_iqr_anomalies(
    df: pd.DataFrame,
    *,
    columns: list[str] | None = None,
    multiplier: float = 1.5,
    min_observations: int = 5,
) -> tuple[list[AnomalyFinding], list[dict[str, str]]]:
    """Detect outliers beyond [Q1 - k*IQR, Q3 + k*IQR]."""
    findings: list[AnomalyFinding] = []
    skipped: list[dict[str, str]] = []

    for col in _usable_numeric_columns(df, columns, skipped):
        finite_vals, finite_idx, _ = _extract_finite(df[col], col, AnomalyMethod.IQR)
        if len(finite_vals) < min_observations:
            skipped.append({"column": col, "method": "iqr", "reason": f"Fewer than {min_observations} finite values."})
            continue

        q1, q3 = np.percentile(finite_vals, [25, 75])
        iqr = float(q3 - q1)
        if iqr == 0.0:
            skipped.append({"column": col, "method": "iqr", "reason": "Zero IQR (middle 50% values are identical)."})
            continue

        lower = float(q1 - multiplier * iqr)
        upper = float(q3 + multiplier * iqr)
        skew = _safe_skew(finite_vals)
        skewed = abs(skew) > 1.2

        mask = (finite_vals < lower) | (finite_vals > upper)
        if not np.any(mask):
            continue

        distances = np.where(
            finite_vals < q1,
            (q1 - finite_vals) / iqr,
            np.where(finite_vals > q3, (finite_vals - q3) / iqr, 0.0),
        )
        flagged_positions = np.where(mask)[0]
        ordered = flagged_positions[np.argsort(-distances[flagged_positions])]

        for pos in ordered[:MAX_ROW_FINDINGS_PER_COLUMN]:
            val = float(finite_vals[pos])
            dist = float(distances[pos])
            sev = classify_iqr_severity(dist, multiplier, skewed=skewed)
            row_idx = _to_row_index(finite_idx[pos])
            findings.append(
                AnomalyFinding(
                    anomaly_type="statistical_outlier",
                    method=AnomalyMethod.IQR,
                    column_name=col,
                    row_index=row_idx,
                    observed_value=f"{val:.6g}",
                    expected_json={
                        "variant": "iqr",
                        "row_index": row_idx,
                        "q1": round(float(q1), 6),
                        "q3": round(float(q3), 6),
                        "iqr": round(iqr, 6),
                        "multiplier": multiplier,
                        "expected_range": [round(lower, 4), round(upper, 4)],
                        "total_flagged_in_column": int(len(ordered)),
                    },
                    anomaly_score=round(dist, 6),
                    severity=sev,
                    explanation=(
                        f"Row {row_idx} in '{col}' ({val:.6g}) falls outside IQR bounds [{lower:.4g}, {upper:.4g}]."
                    ),
                    recommended_steps=[
                        f"Verify whether '{col}'={val:.6g} at row {row_idx} is a genuine extreme observation or data issue.",
                    ],
                )
            )
    return findings, skipped


def _usable_numeric_columns(
    df: pd.DataFrame,
    columns: list[str] | None,
    skipped: list[dict[str, str]],
) -> list[str]:
    candidates = [str(c) for c in (columns if columns is not None else df.columns) if c in df.columns]
    usable: list[str] = []
    for col in candidates:
        series = df[col]
        if pd.api.types.is_bool_dtype(series):
            skipped.append({"column": col, "method": "statistical", "reason": "Boolean column skipped."})
            continue
        if not pd.api.types.is_numeric_dtype(series):
            # Only treat object columns as numeric if >= 80% of non-null values parse cleanly
            non_null = series.dropna()
            if non_null.empty:
                skipped.append({"column": col, "method": "statistical", "reason": "Empty column skipped."})
                continue
            parsed = pd.to_numeric(non_null, errors="coerce")
            if parsed.notna().mean() < 0.8:
                skipped.append({"column": col, "method": "statistical", "reason": "Non-numeric column skipped."})
                continue
        usable.append(col)
    return usable


def _extract_finite(
    series: pd.Series,
    col: str,
    method: AnomalyMethod,
) -> tuple[np.ndarray, np.ndarray, list[AnomalyFinding]]:
    numeric = pd.to_numeric(series, errors="coerce")
    non_null_mask = numeric.notna()
    arr = numeric[non_null_mask].to_numpy(dtype=np.float64, copy=False)
    idx_arr = numeric.index[non_null_mask].to_numpy()

    inf_mask = np.isinf(arr)
    inf_findings: list[AnomalyFinding] = []
    if np.any(inf_mask):
        inf_positions = np.where(inf_mask)[0]
        for pos in inf_positions[:5]:
            row_idx = _to_row_index(idx_arr[pos])
            inf_findings.append(
                AnomalyFinding(
                    anomaly_type="non_finite_value",
                    method=method,
                    column_name=col,
                    row_index=row_idx,
                    observed_value=str(arr[pos]),
                    expected_json={"row_index": row_idx, "expected": "finite numeric value", "total_infinite": int(np.sum(inf_mask))},
                    anomaly_score=None,
                    severity=AnomalySeverity.HIGH,
                    explanation=f"Row {row_idx} in '{col}' contains non-finite value ({arr[pos]}).",
                    recommended_steps=[f"Inspect upstream calculation or import for non-finite values in '{col}'."],
                )
            )
    finite_mask = np.isfinite(arr)
    return arr[finite_mask], idx_arr[finite_mask], inf_findings


def _safe_skew(arr: np.ndarray) -> float:
    if len(arr) < 3 or np.std(arr) == 0:
        return 0.0
    val = float(pd.Series(arr).skew())
    return 0.0 if np.isnan(val) else val


def _to_row_index(raw_idx: Any) -> int | str:
    if isinstance(raw_idx, (int, np.integer)):
        return int(raw_idx)
    return str(raw_idx)
