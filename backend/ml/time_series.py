"""Time-series anomaly detection: rolling moving average, trend, and seasonal spikes/drops."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from backend.database.models import AnomalyMethod, AnomalySeverity
from backend.ml.scoring import AnomalyFinding, classify_zscore_severity


def detect_time_series_anomalies(
    df: pd.DataFrame,
    *,
    date_column: str | None = None,
    value_columns: list[str] | None = None,
    freq: str = "D",
    window: int = 7,
    z_threshold: float = 2.5,
    min_periods: int = 7,
) -> tuple[list[AnomalyFinding], dict[str, Any]]:
    """Detect spikes, drops, moving-average, trend, and seasonal deviations over time."""
    meta: dict[str, Any] = {
        "date_column": date_column,
        "freq": freq,
        "window": window,
        "periods_evaluated": 0,
        "skipped_reason": None,
    }
    if freq not in {"D", "W"}:
        freq = "D"

    chosen_date_col = date_column or _auto_detect_date_column(df)
    meta["date_column"] = chosen_date_col
    if chosen_date_col is None or chosen_date_col not in df.columns:
        meta["skipped_reason"] = "No valid date column available for time-series anomaly detection."
        return [], meta

    parsed_dates = pd.to_datetime(df[chosen_date_col], errors="coerce", format="mixed")
    valid_mask = parsed_dates.notna()
    if int(valid_mask.sum()) < min_periods:
        meta["skipped_reason"] = f"Insufficient valid date rows ({int(valid_mask.sum())} < {min_periods})."
        return [], meta

    work = df.loc[valid_mask].copy()
    work["_ts_date"] = parsed_dates[valid_mask]
    work.set_index("_ts_date", inplace=True)

    # 1. Record volume per period
    volume_series = work.resample(freq).size().astype(np.float64)
    required_len = max(min_periods, window + 2)
    if len(volume_series) < required_len:
        meta["skipped_reason"] = (
            f"Time-series detection requires at least {required_len} {freq} periods (found {len(volume_series)})."
        )
        return [], meta

    meta["periods_evaluated"] = int(len(volume_series))
    findings: list[AnomalyFinding] = []
    findings.extend(
        _analyze_series(
            volume_series,
            series_label="record_volume",
            column_name=chosen_date_col,
            freq=freq,
            window=window,
            z_threshold=z_threshold,
        )
    )

    # 2. Numeric column periodic totals
    numeric_cols = _select_ts_numeric_columns(df, value_columns, exclude=chosen_date_col)[:4]
    for col in numeric_cols:
        num = pd.to_numeric(work[col], errors="coerce").dropna()
        if len(num) < required_len:
            continue
        agg_series = num.resample(freq).sum().astype(np.float64)
        if len(agg_series) >= required_len:
            findings.extend(
                _analyze_series(
                    agg_series,
                    series_label=col,
                    column_name=col,
                    freq=freq,
                    window=window,
                    z_threshold=z_threshold,
                )
            )

    return findings, meta


def _analyze_series(
    series: pd.Series,
    *,
    series_label: str,
    column_name: str,
    freq: str,
    window: int,
    z_threshold: float,
) -> list[AnomalyFinding]:
    findings: list[AnomalyFinding] = []
    # Shift by 1 so the current point does not inflate its own rolling baseline
    rolling_mean = series.rolling(window=window, min_periods=max(3, window // 2)).mean().shift(1)
    rolling_std = series.rolling(window=window, min_periods=max(3, window // 2)).std(ddof=1).shift(1)

    # Linear trend baseline across entire series
    x = np.arange(len(series), dtype=np.float64)
    y = series.to_numpy(dtype=np.float64)
    slope, intercept = np.polyfit(x, y, 1) if len(y) >= 3 and np.std(x) > 0 else (0.0, float(np.mean(y)))
    trend_pred = slope * x + intercept
    trend_res = y - trend_pred
    trend_std = float(np.std(trend_res, ddof=1)) if len(trend_res) > 2 else 0.0

    # Seasonal day-of-week check when >= 14 daily observations exist
    use_dow_seasonal = freq == "D" and len(series) >= 14
    dow_stats = (
        series.groupby(series.index.dayofweek).agg(["mean", "std"]) if use_dow_seasonal else None
    )

    flagged_dates: set[str] = set()
    for pos, (ts, obs) in enumerate(series.items()):
        ts_str = ts.strftime("%Y-%m-%d")
        mu = rolling_mean.iloc[pos]
        sd = rolling_std.iloc[pos]

        if pd.notna(mu) and pd.notna(sd) and float(sd) > 0:
            z = (float(obs) - float(mu)) / float(sd)
            if abs(z) >= z_threshold:
                direction = "spike" if z > 0 else "drop"
                sev = classify_zscore_severity(abs(z), z_threshold, skewed=False)
                flagged_dates.add(ts_str)
                findings.append(
                    AnomalyFinding(
                        anomaly_type="time_series_anomaly",
                        method=AnomalyMethod.MOVING_AVERAGE,
                        column_name=column_name,
                        row_index=ts_str,
                        observed_value=f"{float(obs):.4g}",
                        expected_json={
                            "period": ts_str,
                            "series": series_label,
                            "moving_average": round(float(mu), 4),
                            "rolling_std": round(float(sd), 4),
                            "expected_range": [
                                round(float(mu) - z_threshold * float(sd), 4),
                                round(float(mu) + z_threshold * float(sd), 4),
                            ],
                            "direction": direction,
                        },
                        anomaly_score=round(abs(z), 6),
                        severity=sev,
                        explanation=(
                            f"Time-series {direction} in '{series_label}' on {ts_str}: "
                            f"observed {float(obs):.4g} vs moving avg {float(mu):.4g} (z={z:.2f})."
                        ),
                        recommended_steps=[f"Inspect events or batch loads on {ts_str} for '{series_label}'."],
                    )
                )
                continue

        if trend_std > 0 and pos >= window:
            tz = float(trend_res[pos] / trend_std)
            if abs(tz) >= z_threshold + 0.5:
                flagged_dates.add(ts_str)
                findings.append(
                    AnomalyFinding(
                        anomaly_type="time_series_anomaly",
                        method=AnomalyMethod.MOVING_AVERAGE,
                        column_name=column_name,
                        row_index=ts_str,
                        observed_value=f"{float(obs):.4g}",
                        expected_json={
                            "period": ts_str,
                            "series": series_label,
                            "variant": "trend_deviation",
                            "trend_expected": round(float(trend_pred[pos]), 4),
                            "trend_std": round(trend_std, 4),
                        },
                        anomaly_score=round(abs(tz), 6),
                        severity=AnomalySeverity.MEDIUM,
                        explanation=f"Trend deviation in '{series_label}' on {ts_str}: observed {float(obs):.4g} vs trend {float(trend_pred[pos]):.4g}.",
                        recommended_steps=[f"Review underlying trend change around {ts_str}."],
                    )
                )
                continue

        if dow_stats is not None and ts_str not in flagged_dates:
            dow = ts.dayofweek
            d_mean = float(dow_stats.loc[dow, "mean"])
            d_std = float(dow_stats.loc[dow, "std"]) if pd.notna(dow_stats.loc[dow, "std"]) else 0.0
            if d_std > 0:
                sz = (float(obs) - d_mean) / d_std
                if abs(sz) >= z_threshold + 0.5:
                    findings.append(
                        AnomalyFinding(
                            anomaly_type="time_series_anomaly",
                            method=AnomalyMethod.MOVING_AVERAGE,
                            column_name=column_name,
                            row_index=ts_str,
                            observed_value=f"{float(obs):.4g}",
                            expected_json={
                                "period": ts_str,
                                "series": series_label,
                                "variant": "seasonal_dow",
                                "day_of_week_mean": round(d_mean, 4),
                            },
                            anomaly_score=round(abs(sz), 6),
                            severity=AnomalySeverity.MEDIUM,
                            explanation=f"Seasonal deviation in '{series_label}' on {ts_str} compared to same weekday average ({d_mean:.4g}).",
                            recommended_steps=[f"Check weekday seasonal pattern for {ts_str}."],
                        )
                    )

    return findings[:20]


def _auto_detect_date_column(df: pd.DataFrame) -> str | None:
    for col in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[col]):
            return str(col)
    for col in df.columns:
        if pd.api.types.is_numeric_dtype(df[col]) or pd.api.types.is_bool_dtype(df[col]):
            continue
        sample = df[col].dropna().head(100)
        if sample.empty:
            continue
        parsed = pd.to_datetime(sample, errors="coerce", format="mixed")
        if parsed.notna().mean() >= 0.9:
            return str(col)
    return None


def _select_ts_numeric_columns(df: pd.DataFrame, value_columns: list[str] | None, *, exclude: str) -> list[str]:
    candidates = [str(c) for c in (value_columns if value_columns is not None else df.columns) if c in df.columns and c != exclude]
    result: list[str] = []
    for col in candidates:
        if pd.api.types.is_bool_dtype(df[col]):
            continue
        if pd.api.types.is_numeric_dtype(df[col]):
            lowered = col.lower()
            if lowered == "id" or lowered.endswith("_id"):
                continue
            result.append(col)
    return result
