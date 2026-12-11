"""Coordinated anomaly detector orchestrating statistical, ML, drift, and time-series checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from backend.ml.drift import detect_drift_anomalies
from backend.ml.isolation_forest import detect_isolation_forest_anomalies
from backend.ml.scoring import AnomalyFinding
from backend.ml.statistical import (
    detect_iqr_anomalies,
    detect_modified_zscore_anomalies,
    detect_zscore_anomalies,
)
from backend.ml.time_series import detect_time_series_anomalies
from backend.profiling.profiler import DataProfiler


@dataclass(frozen=True)
class AnomalyDetectionConfig:
    """Configurable parameters across all Phase 7 detectors."""

    enable_zscore: bool = True
    enable_modified_zscore: bool = True
    enable_iqr: bool = True
    enable_isolation_forest: bool = True
    enable_drift: bool = True
    enable_time_series: bool = True
    zscore_threshold: float = 3.0
    modified_zscore_threshold: float = 3.5
    iqr_multiplier: float = 1.5
    iforest_contamination: float = 0.05
    iforest_random_state: int = 42
    ts_date_column: str | None = None
    ts_freq: str = "D"
    ts_window: int = 7
    ts_z_threshold: float = 2.5
    target_columns: list[str] | None = None


@dataclass(frozen=True)
class AnomalyDetectionReport:
    findings: list[AnomalyFinding]
    summary: dict[str, Any]


class AnomalyDetector:
    """Reusable multi-method anomaly detection coordinator."""

    def detect(
        self,
        df: pd.DataFrame,
        config: AnomalyDetectionConfig | None = None,
        *,
        baseline_profile: dict[str, Any] | None = None,
        current_profile: dict[str, Any] | None = None,
        baseline_fingerprint: str | None = None,
        current_fingerprint: str | None = None,
    ) -> AnomalyDetectionReport:
        cfg = config or AnomalyDetectionConfig()
        findings: list[AnomalyFinding] = []
        skipped_notes: list[dict[str, Any]] = []
        ml_meta: dict[str, Any] = {}
        ts_meta: dict[str, Any] = {}

        if cfg.enable_zscore:
            f, s = detect_zscore_anomalies(df, columns=cfg.target_columns, threshold=cfg.zscore_threshold)
            findings.extend(f)
            skipped_notes.extend(s)

        if cfg.enable_modified_zscore:
            f, s = detect_modified_zscore_anomalies(df, columns=cfg.target_columns, threshold=cfg.modified_zscore_threshold)
            findings.extend(f)
            skipped_notes.extend(s)

        if cfg.enable_iqr:
            f, s = detect_iqr_anomalies(df, columns=cfg.target_columns, multiplier=cfg.iqr_multiplier)
            findings.extend(f)
            skipped_notes.extend(s)

        if cfg.enable_isolation_forest:
            f, ml_meta = detect_isolation_forest_anomalies(
                df,
                columns=cfg.target_columns,
                contamination=cfg.iforest_contamination,
                random_state=cfg.iforest_random_state,
            )
            findings.extend(f)

        if cfg.enable_drift and baseline_profile is not None:
            curr_prof = current_profile if current_profile is not None else DataProfiler().profile_dataframe(df)
            findings.extend(
                detect_drift_anomalies(
                    baseline_profile,
                    curr_prof,
                    baseline_fingerprint=baseline_fingerprint,
                    current_fingerprint=current_fingerprint,
                )
            )

        if cfg.enable_time_series:
            f, ts_meta = detect_time_series_anomalies(
                df,
                date_column=cfg.ts_date_column,
                value_columns=cfg.target_columns,
                freq=cfg.ts_freq,
                window=cfg.ts_window,
                z_threshold=cfg.ts_z_threshold,
            )
            findings.extend(f)

        severity_counts: dict[str, int] = {"low": 0, "medium": 0, "high": 0, "critical": 0}
        type_counts: dict[str, int] = {}
        method_counts: dict[str, int] = {}
        for item in findings:
            severity_counts[item.severity.value] = severity_counts.get(item.severity.value, 0) + 1
            type_counts[item.anomaly_type] = type_counts.get(item.anomaly_type, 0) + 1
            method_counts[item.method.value] = method_counts.get(item.method.value, 0) + 1

        summary = {
            "total_anomalies": len(findings),
            "severity_counts": severity_counts,
            "type_counts": type_counts,
            "method_counts": method_counts,
            "isolation_forest": ml_meta,
            "time_series": ts_meta,
            "skipped_notes": skipped_notes[:30],
            "note": "Statistical and ML anomalies are separate from the Data Quality Score and are never auto-deleted.",
        }
        return AnomalyDetectionReport(findings=findings, summary=summary)
