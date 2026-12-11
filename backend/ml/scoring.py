"""Unified anomaly finding model and severity classification rules."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from backend.database.models import AnomalyMethod, AnomalySeverity


@dataclass(frozen=True)
class AnomalyFinding:
    """Normalized anomaly record produced by statistical, ML, drift, or time-series detectors."""

    anomaly_type: str
    method: AnomalyMethod
    column_name: str | None
    row_index: int | str | None
    observed_value: str
    expected_json: dict[str, Any]
    anomaly_score: float | None
    severity: AnomalySeverity
    explanation: str
    recommended_steps: list[str] = field(default_factory=list)


def classify_zscore_severity(abs_z: float, threshold: float, *, skewed: bool = False) -> AnomalySeverity:
    """Classify Z-score or Modified Z-score severity while tempering naturally skewed tails."""
    excess = abs_z - threshold
    if skewed:
        if excess >= 3.5:
            return AnomalySeverity.HIGH
        if excess >= 1.5:
            return AnomalySeverity.MEDIUM
        return AnomalySeverity.LOW

    if excess >= 3.0:
        return AnomalySeverity.CRITICAL
    if excess >= 1.5:
        return AnomalySeverity.HIGH
    if excess >= 0.5:
        return AnomalySeverity.MEDIUM
    return AnomalySeverity.LOW


def classify_iqr_severity(iqr_distance: float, multiplier: float, *, skewed: bool = False) -> AnomalySeverity:
    """Classify IQR outlier severity from normalized distance beyond quartiles."""
    if skewed:
        if iqr_distance >= multiplier * 3.0:
            return AnomalySeverity.HIGH
        if iqr_distance >= multiplier * 1.5:
            return AnomalySeverity.MEDIUM
        return AnomalySeverity.LOW

    if iqr_distance >= multiplier * 3.0:
        return AnomalySeverity.CRITICAL
    if iqr_distance >= multiplier * 2.0:
        return AnomalySeverity.HIGH
    if iqr_distance >= multiplier * 1.25:
        return AnomalySeverity.MEDIUM
    return AnomalySeverity.LOW


def classify_iforest_severity(normalized_score: float) -> AnomalySeverity:
    """Classify normalized [0, 1] Isolation Forest anomaly score into severity levels."""
    if normalized_score >= 0.88:
        return AnomalySeverity.CRITICAL
    if normalized_score >= 0.68:
        return AnomalySeverity.HIGH
    if normalized_score >= 0.45:
        return AnomalySeverity.MEDIUM
    return AnomalySeverity.LOW


def classify_ratio_severity(abs_pct_change: float) -> AnomalySeverity:
    """Classify volume/missingness percentage change severity."""
    if abs_pct_change >= 75.0:
        return AnomalySeverity.CRITICAL
    if abs_pct_change >= 45.0:
        return AnomalySeverity.HIGH
    if abs_pct_change >= 20.0:
        return AnomalySeverity.MEDIUM
    return AnomalySeverity.LOW
