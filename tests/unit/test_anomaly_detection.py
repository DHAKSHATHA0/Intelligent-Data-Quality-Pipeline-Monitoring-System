"""Unit tests for Phase 7 statistical, Isolation Forest, drift, and time-series anomaly detectors."""

from __future__ import annotations

import numpy as np
import pandas as pd

from backend.database.models import AnomalyMethod, AnomalySeverity
from backend.ml.anomaly_detector import AnomalyDetectionConfig, AnomalyDetector
from backend.ml.drift import detect_drift_anomalies
from backend.ml.isolation_forest import detect_isolation_forest_anomalies, select_iforest_features
from backend.ml.statistical import (
    detect_iqr_anomalies,
    detect_modified_zscore_anomalies,
    detect_zscore_anomalies,
)
from backend.ml.time_series import detect_time_series_anomalies
from backend.profiling.profiler import DataProfiler


def test_statistical_zscore_modified_zscore_iqr_and_edge_cases() -> None:
    df = pd.DataFrame(
        {
            "metric": [10.0, 11.0, 10.5, 9.8, 10.2, 10.1, 10.4, 9.9, 10.3, 10.0, 10.2, 500.0, None],
            "constant": [5.0] * 13,
            "with_inf": [1.0, 2.0, 1.5, 1.8, 1.2, 1.4, np.inf, 1.3, 1.1, 1.6, 1.7, 1.5, 1.2],
            "tiny": [1.0, 2.0, None, None, None, None, None, None, None, None, None, None, None],
        }
    )

    z_findings, z_skipped = detect_zscore_anomalies(df, threshold=2.5)
    assert any(f.column_name == "metric" and f.row_index == 11 for f in z_findings)
    assert any(f.column_name == "with_inf" and f.anomaly_type == "non_finite_value" for f in z_findings)
    assert any(s["column"] == "constant" for s in z_skipped)
    assert any(s["column"] == "tiny" for s in z_skipped)

    mz_findings, _ = detect_modified_zscore_anomalies(df, threshold=3.5)
    assert any(f.column_name == "metric" and f.row_index == 11 and f.expected_json["variant"] == "modified_zscore_mad" for f in mz_findings)

    iqr_findings, _ = detect_iqr_anomalies(df, multiplier=1.5)
    assert any(f.column_name == "metric" and f.row_index == 11 and f.severity in {AnomalySeverity.HIGH, AnomalySeverity.CRITICAL} for f in iqr_findings)


def test_isolation_forest_multivariate_leakage_guard_and_reproducibility() -> None:
    rng = np.random.default_rng(7)
    n = 40
    x = rng.normal(50.0, 3.0, size=n)
    y = 2.0 * x + rng.normal(0.0, 1.0, size=n)
    # Multivariate anomaly: x is slightly elevated, y breaks the linear relationship strongly
    x[5] = 65.0
    y[5] = 10.0

    df = pd.DataFrame(
        {
            "order_id": list(range(1000, 1000 + n)),
            "x_feature": x,
            "y_feature": y,
            "const_col": [1.0] * n,
            "label": ["ok"] * n,
        }
    )

    selected, excluded = select_iforest_features(df)
    assert "order_id" not in selected
    assert "const_col" not in selected
    assert "label" not in selected
    assert selected == ["x_feature", "y_feature"]
    assert any(e["column"] == "order_id" for e in excluded)

    f1, meta1 = detect_isolation_forest_anomalies(df, contamination=0.05, random_state=42)
    f2, _ = detect_isolation_forest_anomalies(df, contamination=0.05, random_state=42)
    assert meta1["skipped_reason"] is None
    assert len(f1) >= 1
    assert any(item.row_index == 5 and item.method == AnomalyMethod.ISOLATION_FOREST for item in f1)
    assert [item.row_index for item in f1] == [item.row_index for item in f2]

    # Small / single-feature dataset skips gracefully without forcing ML
    small_df = pd.DataFrame({"only_one": [1.0, 2.0, 3.0]})
    f_small, meta_small = detect_isolation_forest_anomalies(small_df)
    assert f_small == []
    assert meta_small["skipped_reason"] is not None


def test_drift_volume_schema_and_distribution_detection() -> None:
    base_df = pd.DataFrame(
        {
            "price": [10.0, 11.0, 12.0, 10.5, 11.5, 10.0],
            "category": ["A", "B", "A", "B", "A", "B"],
            "legacy": ["1", "2", "3", "4", "5", "6"],
        }
    )
    curr_df = pd.DataFrame(
        {
            "price": [95.0, 105.0, None, None],
            "category": ["A", "Z_NEW", "Y_NEW", "X_NEW"],
            "legacy": ["1", "bad", "3", "4"],
            "extra_col": [1, 2, 3, 4],
        }
    )
    profiler = DataProfiler()
    base_prof = profiler.profile_dataframe(base_df)
    curr_prof = profiler.profile_dataframe(curr_df)

    findings = detect_drift_anomalies(base_prof, curr_prof)
    methods = {f.method for f in findings}
    types = {f.anomaly_type for f in findings}
    assert AnomalyMethod.SCHEMA_CHANGE in methods
    assert AnomalyMethod.ROW_COUNT in methods
    assert AnomalyMethod.MISSING_SPIKE in methods
    assert AnomalyMethod.DISTRIBUTION_SHIFT in methods
    assert AnomalyMethod.NEW_CATEGORY in methods
    assert "schema_drift" in types
    assert "volume_anomaly" in types
    assert "distribution_drift" in types


def test_time_series_anomaly_detection_and_coordinator() -> None:
    dates = pd.date_range("2026-01-01", periods=20, freq="D")
    rows = []
    for idx, dt in enumerate(dates):
        # Normal ~2 rows/day; day 16 spikes to 25 rows
        count = 25 if idx == 16 else 2
        for _ in range(count):
            rows.append({"event_date": dt.strftime("%Y-%m-%d"), "amount": 100.0 if idx != 16 else 500.0})
    df = pd.DataFrame(rows)

    ts_findings, ts_meta = detect_time_series_anomalies(df, date_column="event_date", freq="D", window=7, z_threshold=2.5)
    assert ts_meta["skipped_reason"] is None
    assert any(f.row_index == "2026-01-17" and f.method == AnomalyMethod.MOVING_AVERAGE for f in ts_findings)

    # Insufficient periods skips safely
    short_df = pd.DataFrame({"event_date": ["2026-01-01", "2026-01-02"], "amount": [10.0, 20.0]})
    short_findings, short_meta = detect_time_series_anomalies(short_df, date_column="event_date")
    assert short_findings == []
    assert short_meta["skipped_reason"] is not None

    report = AnomalyDetector().detect(df, AnomalyDetectionConfig(ts_date_column="event_date"))
    assert report.summary["total_anomalies"] >= 1
    assert "separate from the Data Quality Score" in report.summary["note"]
