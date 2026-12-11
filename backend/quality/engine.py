"""Coordinated validation execution combining Great Expectations and custom rules."""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from backend.quality.ge_adapter import GreatExpectationsAdapter
from backend.quality.rules import RuleCheckOutcome, RuleSpec, evaluate_rule_custom
from backend.quality.scoring import QualityScoreSummary, calculate_quality_score


class DataQualityEngine:
    """Evaluate configured rules against a DataFrame and compute transparent scores."""

    def __init__(self, ge_adapter: GreatExpectationsAdapter | None = None) -> None:
        self.ge_adapter = ge_adapter or GreatExpectationsAdapter()

    def evaluate(
        self,
        df: pd.DataFrame,
        rules: list[RuleSpec],
        *,
        engine_mode: str = "auto",
        reference_time: datetime | None = None,
    ) -> tuple[list[RuleCheckOutcome], QualityScoreSummary]:
        """Run all `rules` using `auto`, `custom`, or `great_expectations` mode."""
        if engine_mode not in {"auto", "custom", "great_expectations"}:
            raise ValueError("engine_mode must be 'auto', 'custom', or 'great_expectations'.")

        use_gx = engine_mode != "custom" and self.ge_adapter.is_available()
        gx_batch = self.ge_adapter.create_batch(df) if use_gx else None

        outcomes: list[RuleCheckOutcome] = []
        for rule in rules:
            outcome: RuleCheckOutcome | None = None
            if use_gx:
                outcome = self.ge_adapter.evaluate_rule(df, rule, batch=gx_batch)
            if outcome is None:
                outcome = evaluate_rule_custom(df, rule, reference_time=reference_time)
            outcomes.append(outcome)

        score_summary = calculate_quality_score(outcomes, row_count=int(len(df)))
        return outcomes, score_summary
