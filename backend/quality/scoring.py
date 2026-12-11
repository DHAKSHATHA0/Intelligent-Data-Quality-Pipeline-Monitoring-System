"""Weighted quality score calculation following docs/QUALITY_SCORE.md."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.database.models import CheckStatus, QualityDimension, RuleSeverity
from backend.quality.rules import RuleCheckOutcome

STATUS_CREDITS: dict[CheckStatus, float] = {
    CheckStatus.PASSED: 1.0,
    CheckStatus.WARNING: 0.5,
    CheckStatus.FAILED: 0.0,
}


@dataclass(frozen=True)
class QualityScoreSummary:
    quality_score: float | None
    has_critical_failure: bool
    passed_count: int
    failed_count: int
    warning_count: int
    skipped_count: int
    unavailable_count: int
    dimension_scores: dict[str, dict[str, Any]]
    explainable_breakdown: dict[str, Any]


def calculate_quality_score(
    outcomes: list[RuleCheckOutcome],
    *,
    row_count: int,
) -> QualityScoreSummary:
    """Compute overall and dimension-wise quality scores per docs/QUALITY_SCORE.md."""
    passed_count = sum(1 for o in outcomes if o.status == CheckStatus.PASSED)
    failed_count = sum(1 for o in outcomes if o.status == CheckStatus.FAILED)
    warning_count = sum(1 for o in outcomes if o.status == CheckStatus.WARNING)
    skipped_count = sum(1 for o in outcomes if o.status == CheckStatus.SKIPPED)
    unavailable_count = sum(1 for o in outcomes if o.status == CheckStatus.UNAVAILABLE)

    has_critical_failure = any(
        o.severity == RuleSeverity.CRITICAL and o.status == CheckStatus.FAILED for o in outcomes
    )

    dimension_scores: dict[str, dict[str, Any]] = {}
    for dim in QualityDimension:
        dim_outcomes = [o for o in outcomes if o.dimension == dim]
        if not dim_outcomes:
            continue
        dim_score, dim_num, dim_den = _weighted_score(dim_outcomes, row_count=row_count)
        dimension_scores[dim.value] = {
            "score": dim_score,
            "passed": sum(1 for o in dim_outcomes if o.status == CheckStatus.PASSED),
            "failed": sum(1 for o in dim_outcomes if o.status == CheckStatus.FAILED),
            "warning": sum(1 for o in dim_outcomes if o.status == CheckStatus.WARNING),
            "skipped": sum(1 for o in dim_outcomes if o.status == CheckStatus.SKIPPED),
            "unavailable": sum(1 for o in dim_outcomes if o.status == CheckStatus.UNAVAILABLE),
            "weighted_credit_sum": round(dim_num, 4),
            "applicable_weight_sum": round(dim_den, 4),
        }

    if row_count == 0:
        overall_score: float | None = 0.00
        has_critical_failure = True
        numerator = 0.0
        denominator = sum(float(o.weight) for o in outcomes if o.status in STATUS_CREDITS)
        note = "Empty dataset (0 rows) receives a 0.00 score and critical failure flag."
    else:
        overall_score, numerator, denominator = _weighted_score(outcomes, row_count=row_count)
        note = (
            "Weighted adherence score across configured checks (not a universal data accuracy score)."
            if overall_score is not None
            else "No applicable checks were evaluated (all checks skipped or unavailable)."
        )

    rule_contributions = [
        {
            "rule_name": o.rule_name,
            "dimension": o.dimension.value,
            "severity": o.severity.value,
            "status": o.status.value,
            "weight": float(o.weight),
            "credit_factor": STATUS_CREDITS.get(o.status),
            "weighted_credit": (
                round(float(o.weight) * STATUS_CREDITS[o.status], 4)
                if o.status in STATUS_CREDITS and row_count > 0
                else (0.0 if row_count == 0 and o.status in STATUS_CREDITS else None)
            ),
            "failed_row_count": o.failed_row_count,
        }
        for o in outcomes
    ]

    return QualityScoreSummary(
        quality_score=overall_score,
        has_critical_failure=has_critical_failure,
        passed_count=passed_count,
        failed_count=failed_count,
        warning_count=warning_count,
        skipped_count=skipped_count,
        unavailable_count=unavailable_count,
        dimension_scores=dimension_scores,
        explainable_breakdown={
            "formula": "round(100 * sum(w_i * c_i) / sum(w_i), 2)",
            "credits": {"passed": 1.0, "warning": 0.5, "failed": 0.0},
            "row_count": row_count,
            "weighted_credit_sum": round(numerator, 4),
            "applicable_weight_sum": round(denominator, 4),
            "note": note,
            "rule_contributions": rule_contributions,
        },
    )


def _weighted_score(
    outcomes: list[RuleCheckOutcome],
    *,
    row_count: int,
) -> tuple[float | None, float, float]:
    applicable = [o for o in outcomes if o.status in STATUS_CREDITS]
    weight_sum = sum(float(o.weight) for o in applicable)
    if row_count == 0:
        return 0.00, 0.0, weight_sum
    if weight_sum <= 0:
        return None, 0.0, 0.0
    credit_sum = sum(float(o.weight) * STATUS_CREDITS[o.status] for o in applicable)
    score = round(100.0 * (credit_sum / weight_sum), 2)
    return score, credit_sum, weight_sum
