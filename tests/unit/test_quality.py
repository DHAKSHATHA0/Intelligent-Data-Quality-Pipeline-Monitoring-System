"""Unit tests for Phase 4 validation rules, GX adapter fallback, scoring, and comparison."""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest

from backend.database.models import CheckStatus, QualityDimension, RuleSeverity
from backend.quality.comparison import compare_validation_runs
from backend.quality.engine import DataQualityEngine
from backend.quality.ge_adapter import GreatExpectationsAdapter
from backend.quality.rules import (
    MAX_FAILED_ROW_SAMPLES,
    RuleCheckOutcome,
    RuleSpec,
    evaluate_rule_custom,
    validate_rule_definition,
)
from backend.quality.scoring import calculate_quality_score
from backend.services.errors import QualityError


def _rule(
    name: str,
    dim: QualityDimension,
    rule_type: str,
    col: str | None = None,
    cfg: dict | None = None,
    sev: RuleSeverity = RuleSeverity.CRITICAL,
    weight: float = 10.0,
    enabled: bool = True,
) -> RuleSpec:
    return RuleSpec(
        id=None,
        name=name,
        dimension=dim,
        rule_type=rule_type,
        column_name=col,
        config=cfg or {},
        severity=sev,
        weight=weight,
        enabled=enabled,
    )


def test_validate_rule_definition_rejects_invalid_inputs() -> None:
    with pytest.raises(QualityError):
        validate_rule_definition(
            name="Mismatch",
            dimension=QualityDimension.UNIQUENESS,
            rule_type="not_null",
            column_name="id",
            config={},
            weight=10.0,
        )
    with pytest.raises(QualityError):
        validate_rule_definition(
            name="Bad regex",
            dimension=QualityDimension.VALIDITY,
            rule_type="regex_match",
            column_name="email",
            config={"pattern": "[unclosed"},
            weight=10.0,
        )
    with pytest.raises(QualityError):
        validate_rule_definition(
            name="Bad weight",
            dimension=QualityDimension.COMPLETENESS,
            rule_type="min_row_count",
            column_name=None,
            config={"min_rows": 1},
            weight=0.0,
        )


def test_all_validation_dimensions_and_severity_handling() -> None:
    df = pd.DataFrame(
        {
            "order_id": [1, 2, 2, 4],
            "email": ["a@example.com", "bad-email", "c@example.com", None],
            "qty": [2, 3, -1, 5],
            "unit_price": [10.0, 20.0, 15.0, 10.0],
            "total": [20.0, 60.0, 99.0, 50.0],
            "order_date": ["2026-11-20", "2026-11-21", "2026-11-22", "2025-01-01"],
            "ship_date": ["2026-11-22", "2026-11-20", "2026-11-25", "2025-01-02"],
            "status": ["paid", "paid", "pending", "unknown"],
        }
    )
    ref_time = datetime(2026, 11, 27, tzinfo=timezone.utc)

    rules = [
        _rule("Has rows", QualityDimension.COMPLETENESS, "min_row_count", None, {"min_rows": 1}, RuleSeverity.CRITICAL, 10.0),
        _rule("Email not null", QualityDimension.COMPLETENESS, "not_null", "email", {"max_null_pct": 0.0}, RuleSeverity.WARNING, 10.0),
        _rule("Unique ID", QualityDimension.UNIQUENESS, "unique_column", "order_id", {"allow_nulls": False}, RuleSeverity.CRITICAL, 20.0),
        _rule("Valid email", QualityDimension.VALIDITY, "regex_match", "email", {"pattern": r"^[^@\s]+@[^@\s]+\.[^@\s]+$"}, RuleSeverity.WARNING, 10.0),
        _rule("Qty positive", QualityDimension.VALIDITY, "positive_values", "qty", {"allow_zero": False}, RuleSeverity.CRITICAL, 10.0),
        _rule("Status allowed", QualityDimension.VALIDITY, "allowed_values", "status", {"allowed_values": ["paid", "pending"]}, RuleSeverity.INFO, 10.0),
        _rule("Ship after order", QualityDimension.CONSISTENCY, "column_comparison", "ship_date", {"operator": ">=", "other_column": "order_date"}, RuleSeverity.CRITICAL, 10.0),
        _rule("Total matches qty*price", QualityDimension.CONSISTENCY, "total_equals_product", "total", {"left_column": "qty", "right_column": "unit_price", "tolerance": 0.01}, RuleSeverity.CRITICAL, 10.0),
        _rule("Recent orders", QualityDimension.TIMELINESS, "max_age_days", "order_date", {"max_age_days": 30}, RuleSeverity.WARNING, 10.0),
        _rule("Accuracy unconfigured", QualityDimension.ACCURACY, "reference_values", "status", {}, RuleSeverity.WARNING, 10.0),
        _rule("Disabled check", QualityDimension.COMPLETENESS, "column_exists", "missing_col", {}, RuleSeverity.CRITICAL, 10.0, enabled=False),
    ]

    outcomes = [evaluate_rule_custom(df, r, reference_time=ref_time) for r in rules]
    by_name = {o.rule_name: o for o in outcomes}

    assert by_name["Has rows"].status == CheckStatus.PASSED
    assert by_name["Email not null"].status == CheckStatus.WARNING
    assert by_name["Email not null"].failed_row_count == 1
    assert by_name["Unique ID"].status == CheckStatus.FAILED
    assert by_name["Unique ID"].failed_row_count == 2
    assert by_name["Valid email"].status == CheckStatus.WARNING
    assert by_name["Qty positive"].status == CheckStatus.FAILED
    assert by_name["Status allowed"].status == CheckStatus.WARNING
    assert by_name["Status allowed"].details["informational"] is True
    assert by_name["Ship after order"].status == CheckStatus.FAILED
    assert by_name["Total matches qty*price"].status == CheckStatus.FAILED
    assert by_name["Recent orders"].status == CheckStatus.WARNING
    assert by_name["Accuracy unconfigured"].status == CheckStatus.UNAVAILABLE
    assert by_name["Disabled check"].status == CheckStatus.SKIPPED


def test_great_expectations_adapter_and_fallback_when_unavailable() -> None:
    df = pd.DataFrame({"id": [1, 2, 3], "price": [10.0, 20.0, -5.0]})
    rules = [
        _rule("Col exists", QualityDimension.COMPLETENESS, "column_exists", "id", {}, RuleSeverity.CRITICAL, 10.0),
        _rule("Not null", QualityDimension.COMPLETENESS, "not_null", "id", {}, RuleSeverity.CRITICAL, 10.0),
        _rule("Price range", QualityDimension.VALIDITY, "numeric_range", "price", {"min_value": 0.0, "max_value": 100.0}, RuleSeverity.CRITICAL, 10.0),
    ]

    gx_adapter = GreatExpectationsAdapter()
    assert gx_adapter.is_available() is True
    outcomes_gx, summary_gx = DataQualityEngine(gx_adapter).evaluate(df, rules, engine_mode="auto")
    assert all(o.details["engine"] == "great_expectations" for o in outcomes_gx)
    assert outcomes_gx[2].status == CheckStatus.FAILED
    assert outcomes_gx[2].failed_row_count == 1
    assert summary_gx.has_critical_failure is True

    # Force GX unavailable and verify custom rules remain fully functional
    unavailable_adapter = GreatExpectationsAdapter()
    unavailable_adapter._gx = None
    outcomes_custom, summary_custom = DataQualityEngine(unavailable_adapter).evaluate(df, rules, engine_mode="auto")
    assert all(o.details["engine"] == "custom_python" for o in outcomes_custom)
    assert summary_custom.quality_score == summary_gx.quality_score


def test_quality_score_formula_empty_dataset_and_unscorable() -> None:
    # 1 passed (w=20 -> 20), 1 warning (w=10 -> 5), 1 failed (w=10 -> 0), 1 skipped (w=50 ignored), 1 unavailable (w=50 ignored)
    # Score = 100 * (25 / 40) = 62.50
    outcomes = [
        RuleCheckOutcome(None, "r1", QualityDimension.COMPLETENESS, RuleSeverity.CRITICAL, 20.0, CheckStatus.PASSED, 0),
        RuleCheckOutcome(None, "r2", QualityDimension.VALIDITY, RuleSeverity.WARNING, 10.0, CheckStatus.WARNING, 2),
        RuleCheckOutcome(None, "r3", QualityDimension.UNIQUENESS, RuleSeverity.CRITICAL, 10.0, CheckStatus.FAILED, 1),
        RuleCheckOutcome(None, "r4", QualityDimension.CONSISTENCY, RuleSeverity.CRITICAL, 50.0, CheckStatus.SKIPPED, 0),
        RuleCheckOutcome(None, "r5", QualityDimension.ACCURACY, RuleSeverity.WARNING, 50.0, CheckStatus.UNAVAILABLE, 0),
    ]
    summary = calculate_quality_score(outcomes, row_count=10)
    assert summary.quality_score == 62.5
    assert summary.has_critical_failure is True
    assert summary.passed_count == 1
    assert summary.warning_count == 1
    assert summary.failed_count == 1
    assert summary.skipped_count == 1
    assert summary.unavailable_count == 1
    assert summary.dimension_scores["completeness"]["score"] == 100.0
    assert summary.dimension_scores["validity"]["score"] == 50.0
    assert summary.dimension_scores["uniqueness"]["score"] == 0.0
    assert summary.dimension_scores["accuracy"]["score"] is None

    # Empty dataset -> 0.00 and critical failure
    empty_summary = calculate_quality_score(outcomes[:1], row_count=0)
    assert empty_summary.quality_score == 0.0
    assert empty_summary.has_critical_failure is True

    # Only skipped/unavailable checks -> None
    unscorable = calculate_quality_score(outcomes[3:], row_count=10)
    assert unscorable.quality_score is None
    assert unscorable.has_critical_failure is False


def test_failed_row_sample_bound_and_history_comparison() -> None:
    df = pd.DataFrame({"val": [-1] * 100})
    rule = _rule("Positive", QualityDimension.VALIDITY, "positive_values", "val", {}, RuleSeverity.CRITICAL, 10.0)
    outcome = evaluate_rule_custom(df, rule)
    assert outcome.failed_row_count == 100
    assert len(outcome.details["failed_samples"]) == MAX_FAILED_ROW_SAMPLES

    diff = compare_validation_runs(
        {"quality_score": 50.0, "has_critical_failure": True, "dimension_scores": {"completeness": {"score": 100.0}, "validity": {"score": 0.0}}},
        [
            {"rule_name": "Not null", "status": "passed", "failed_row_count": 0},
            {"rule_name": "Positive", "status": "failed", "failed_row_count": 5},
        ],
        {"quality_score": 75.0, "has_critical_failure": False, "dimension_scores": {"completeness": {"score": 50.0}, "validity": {"score": 100.0}}},
        [
            {"rule_name": "Not null", "status": "warning", "failed_row_count": 2},
            {"rule_name": "Positive", "status": "passed", "failed_row_count": 0},
        ],
    )
    assert diff["quality_score_delta"] == 25.0
    assert [r["rule_name"] for r in diff["newly_failing_rules"]] == ["Not null"]
    assert [r["rule_name"] for r in diff["resolved_failures"]] == ["Positive"]
    assert len(diff["failure_count_changes"]) == 2
