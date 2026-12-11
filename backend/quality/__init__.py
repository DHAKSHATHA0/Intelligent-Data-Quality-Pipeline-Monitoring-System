"""Data quality validation engine, rules, Great Expectations adapter, and scoring."""

from __future__ import annotations

from backend.quality.comparison import compare_validation_runs
from backend.quality.engine import DataQualityEngine
from backend.quality.ge_adapter import GreatExpectationsAdapter
from backend.quality.rules import (
    RULE_TYPE_DIMENSIONS,
    RuleCheckOutcome,
    RuleSpec,
    evaluate_rule_custom,
    validate_rule_definition,
)
from backend.quality.scoring import QualityScoreSummary, calculate_quality_score

__all__ = [
    "DataQualityEngine",
    "GreatExpectationsAdapter",
    "QualityScoreSummary",
    "RULE_TYPE_DIMENSIONS",
    "RuleCheckOutcome",
    "RuleSpec",
    "calculate_quality_score",
    "compare_validation_runs",
    "evaluate_rule_custom",
    "validate_rule_definition",
]
