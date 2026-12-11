"""Multivariate anomaly detection using Scikit-learn Isolation Forest."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.impute import SimpleImputer
from sklearn.preprocessing import RobustScaler

from backend.database.models import AnomalyMethod
from backend.ml.scoring import AnomalyFinding, classify_iforest_severity

_ID_NAMES: frozenset[str] = frozenset({"id", "row_id", "record_id", "uuid", "index"})


def select_iforest_features(df: pd.DataFrame, *, requested_columns: list[str] | None = None) -> tuple[list[str], list[dict[str, str]]]:
    """Select usable numeric features while excluding identifiers, constants, and sparse columns."""
    candidates = [str(c) for c in (requested_columns if requested_columns is not None else df.columns) if c in df.columns]
    selected: list[str] = []
    excluded: list[dict[str, str]] = []
    n_rows = len(df)

    for col in candidates:
        series = df[col]
        lowered = col.strip().lower()
        if pd.api.types.is_bool_dtype(series):
            excluded.append({"column": col, "reason": "Boolean column excluded."})
            continue
        if not pd.api.types.is_numeric_dtype(series):
            excluded.append({"column": col, "reason": "Non-numeric column excluded."})
            continue

        finite = series.replace([np.inf, -np.inf], np.nan).dropna()
        if n_rows == 0 or (len(finite) / n_rows) < 0.5:
            excluded.append({"column": col, "reason": "Insufficient non-null finite values (<50%)."})
            continue
        if finite.nunique() <= 1:
            excluded.append({"column": col, "reason": "Constant column excluded."})
            continue

        # Prevent identifier leakage when column looks like an ID/surrogate key
        if requested_columns is None:
            is_id_name = lowered in _ID_NAMES or lowered.endswith("_id")
            if is_id_name and pd.api.types.is_integer_dtype(series) and finite.nunique() >= max(10, int(0.9 * len(finite))):
                excluded.append({"column": col, "reason": "Identifier-like integer key excluded to prevent leakage."})
                continue

        selected.append(col)

    return selected, excluded


def detect_isolation_forest_anomalies(
    df: pd.DataFrame,
    *,
    columns: list[str] | None = None,
    contamination: float = 0.05,
    random_state: int = 42,
    min_rows: int = 20,
    max_flagged_rows: int = 25,
) -> tuple[list[AnomalyFinding], dict[str, Any]]:
    """Run reproducible Isolation Forest multivariate anomaly detection."""
    features, excluded = select_iforest_features(df, requested_columns=columns)
    meta: dict[str, Any] = {
        "features_used": features,
        "features_excluded": excluded,
        "contamination": contamination,
        "random_state": random_state,
        "skipped_reason": None,
    }

    if len(df) < min_rows:
        meta["skipped_reason"] = f"Isolation Forest requires at least {min_rows} rows (found {len(df)})."
        return [], meta
    if len(features) < 2:
        meta["skipped_reason"] = "Isolation Forest requires at least 2 usable non-constant numeric features."
        return [], meta

    work = df[features].replace([np.inf, -np.inf], np.nan).astype(np.float64)
    imputer = SimpleImputer(strategy="median")
    imputed = imputer.fit_transform(work)
    scaler = RobustScaler()
    scaled = scaler.fit_transform(imputed)

    bounded_contam = max(0.001, min(float(contamination), 0.49))
    model = IsolationForest(
        contamination=bounded_contam,
        random_state=int(random_state),
        n_estimators=150,
    )
    preds = model.fit_predict(scaled)
    # score_samples returns higher for normal points; negate so higher = more anomalous
    raw_scores = -model.score_samples(scaled)
    s_min = float(np.min(raw_scores))
    s_max = float(np.max(raw_scores))
    norm_scores = (raw_scores - s_min) / (s_max - s_min) if s_max > s_min else np.zeros_like(raw_scores)

    flagged_pos = np.where(preds == -1)[0]
    if len(flagged_pos) == 0:
        return [], meta

    ordered = flagged_pos[np.argsort(-raw_scores[flagged_pos])]
    medians = {feat: float(np.median(imputed[:, idx])) for idx, feat in enumerate(features)}
    findings: list[AnomalyFinding] = []

    for pos in ordered[:max_flagged_rows]:
        row_idx = int(df.index[pos]) if isinstance(df.index[pos], (int, np.integer)) else str(df.index[pos])
        abs_scaled = np.abs(scaled[pos])
        top_feat_indices = np.argsort(-abs_scaled)[:3]
        top_contributors = [
            {
                "feature": features[j],
                "observed": round(float(imputed[pos, j]), 4),
                "feature_median": round(medians[features[j]], 4),
                "robust_z": round(float(scaled[pos, j]), 3),
            }
            for j in top_feat_indices
        ]
        norm_score = float(norm_scores[pos])
        sev = classify_iforest_severity(norm_score)
        lead = top_contributors[0]
        findings.append(
            AnomalyFinding(
                anomaly_type="multivariate_anomaly",
                method=AnomalyMethod.ISOLATION_FOREST,
                column_name=lead["feature"],
                row_index=row_idx,
                observed_value=", ".join(f"{c['feature']}={c['observed']}" for c in top_contributors),
                expected_json={
                    "row_index": row_idx,
                    "features_used": features,
                    "top_contributors": top_contributors,
                    "raw_iforest_score": round(float(raw_scores[pos]), 6),
                    "normalized_score": round(norm_score, 6),
                    "total_flagged_rows": int(len(ordered)),
                },
                anomaly_score=round(norm_score, 6),
                severity=sev,
                explanation=(
                    f"Row {row_idx} flagged as multivariate anomaly (score={norm_score:.2f}); "
                    f"largest deviation in '{lead['feature']}' ({lead['observed']} vs median {lead['feature_median']})."
                ),
                recommended_steps=[
                    f"Inspect multivariate feature combination at row {row_idx}.",
                    "Confirm whether combination reflects rare valid segment or upstream data corruption.",
                ],
            )
        )

    return findings, meta
