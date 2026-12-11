"""Optional Great Expectations adapter with clean fallback to custom Python rules."""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from backend.database.models import CheckStatus, RuleSeverity
from backend.quality.rules import (
    MAX_FAILED_ROW_SAMPLES,
    RuleCheckOutcome,
    RuleSpec,
    extract_failed_samples,
)

logger = logging.getLogger(__name__)


class GreatExpectationsAdapter:
    """Runs supported column/table expectations via an ephemeral GX 1.x Pandas context."""

    SUPPORTED_RULE_TYPES: frozenset[str] = frozenset(
        {
            "column_exists",
            "not_null",
            "min_row_count",
            "unique_column",
            "numeric_range",
            "regex_match",
            "allowed_values",
        }
    )

    def __init__(self) -> None:
        try:
            import great_expectations as gx  # noqa: F401

            self._gx = gx
        except Exception:
            self._gx = None

    def is_available(self) -> bool:
        return self._gx is not None

    def create_batch(self, df: pd.DataFrame) -> Any | None:
        """Create one ephemeral GX Pandas batch for a validation run."""
        if self._gx is None or len(df) == 0 or len(df.columns) == 0:
            return None
        try:
            context = self._gx.get_context(mode="ephemeral")
            datasource = context.data_sources.add_pandas("idq_pandas")
            asset = datasource.add_dataframe_asset("dataset")
            batch_def = asset.add_batch_definition_whole_dataframe("whole")
            return batch_def.get_batch(batch_parameters={"dataframe": df})
        except Exception as exc:
            logger.warning("gx_batch_creation_failed error_type=%s", type(exc).__name__)
            return None

    def evaluate_rule(
        self,
        df: pd.DataFrame,
        rule: RuleSpec,
        *,
        batch: Any | None = None,
    ) -> RuleCheckOutcome | None:
        """Evaluate `rule` with Great Expectations, or return `None` to fall back."""
        if self._gx is None or not rule.enabled or rule.rule_type not in self.SUPPORTED_RULE_TYPES:
            return None
        if len(df) == 0:
            return None
        if rule.rule_type != "min_row_count" and rule.rule_type != "column_exists":
            if not rule.column_name or rule.column_name not in df.columns:
                return None

        expectation = self._build_expectation(df, rule)
        if expectation is None:
            return None

        active_batch = batch or self.create_batch(df)
        if active_batch is None:
            return None

        try:
            validation_result = active_batch.validate(expectation, result_format="SUMMARY")
        except Exception as exc:
            logger.debug(
                "gx_expectation_fallback rule_type=%s error_type=%s",
                rule.rule_type,
                type(exc).__name__,
            )
            return None

        success = bool(validation_result.success)
        result_dict = dict(validation_result.result or {})
        unexpected_count = int(result_dict.get("unexpected_count") or 0)
        if not success and rule.rule_type == "column_exists":
            unexpected_count = 0
        elif not success and rule.rule_type == "min_row_count":
            unexpected_count = len(df)

        status = CheckStatus.PASSED if success else (
            CheckStatus.FAILED if rule.severity == RuleSeverity.CRITICAL else CheckStatus.WARNING
        )

        details: dict[str, Any] = {
            "engine": "great_expectations",
            "expectation_type": type(expectation).__name__,
        }
        if rule.severity == RuleSeverity.INFO and not success:
            details["informational"] = True

        if not success and rule.column_name and rule.column_name in df.columns:
            idx_list = result_dict.get("partial_unexpected_index_list") or []
            if idx_list:
                valid_indices = [idx for idx in idx_list[:MAX_FAILED_ROW_SAMPLES] if idx in df.index]
                if valid_indices:
                    mask = df.index.isin(valid_indices)
                    details["failed_samples"] = extract_failed_samples(df, mask, [rule.column_name])
                    details["sample_limit"] = MAX_FAILED_ROW_SAMPLES

        return RuleCheckOutcome(
            rule_id=rule.id,
            rule_name=rule.name,
            dimension=rule.dimension,
            severity=rule.severity,
            weight=rule.weight,
            status=status,
            failed_row_count=unexpected_count,
            details=details,
        )

    def _build_expectation(self, df: pd.DataFrame, rule: RuleSpec) -> Any | None:
        exp = self._gx.expectations
        col = rule.column_name

        if rule.rule_type == "column_exists":
            return exp.ExpectColumnToExist(column=col)

        if rule.rule_type == "min_row_count":
            min_rows = int(rule.config.get("min_rows", 1))
            return exp.ExpectTableRowCountToBeBetween(min_value=min_rows, max_value=None)

        if rule.rule_type == "not_null":
            max_null_pct = float(rule.config.get("max_null_pct", 0.0))
            mostly = max(0.0, min(1.0, 1.0 - (max_null_pct / 100.0)))
            return exp.ExpectColumnValuesToNotBeNull(column=col, mostly=mostly)

        if rule.rule_type == "unique_column":
            if not bool(rule.config.get("allow_nulls", True)):
                return None
            return exp.ExpectColumnValuesToBeUnique(column=col)

        if rule.rule_type == "numeric_range":
            series = df[col]
            if not pd.api.types.is_numeric_dtype(series) or pd.api.types.is_bool_dtype(series):
                return None
            min_v = rule.config.get("min_value")
            max_v = rule.config.get("max_value")
            return exp.ExpectColumnValuesToBeBetween(
                column=col,
                min_value=float(min_v) if min_v is not None else None,
                max_value=float(max_v) if max_v is not None else None,
            )

        if rule.rule_type == "regex_match":
            return exp.ExpectColumnValuesToMatchRegex(column=col, regex=str(rule.config["pattern"]))

        if rule.rule_type == "allowed_values":
            if not bool(rule.config.get("case_sensitive", True)):
                return None
            allowed = list(rule.config["allowed_values"])
            # GX matches values cleanly when column dtype matches string/object or uniform primitives
            if pd.api.types.is_object_dtype(df[col]) or pd.api.types.is_string_dtype(df[col]):
                return exp.ExpectColumnValuesToBeInSet(column=col, value_set=[str(v) for v in allowed])
            return exp.ExpectColumnValuesToBeInSet(column=col, value_set=allowed)

        return None
