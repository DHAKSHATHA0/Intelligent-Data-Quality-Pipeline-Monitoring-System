"""Configurable custom Python validation rules across data quality dimensions."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from backend.database.models import CheckStatus, QualityDimension, RuleSeverity
from backend.services.errors import QualityError

MAX_FAILED_ROW_SAMPLES = 25

RULE_TYPE_DIMENSIONS: dict[str, QualityDimension] = {
    "column_exists": QualityDimension.COMPLETENESS,
    "not_null": QualityDimension.COMPLETENESS,
    "min_row_count": QualityDimension.COMPLETENESS,
    "unique_column": QualityDimension.UNIQUENESS,
    "no_duplicate_rows": QualityDimension.UNIQUENESS,
    "numeric_range": QualityDimension.VALIDITY,
    "positive_values": QualityDimension.VALIDITY,
    "regex_match": QualityDimension.VALIDITY,
    "allowed_values": QualityDimension.VALIDITY,
    "expected_type": QualityDimension.VALIDITY,
    "date_format": QualityDimension.VALIDITY,
    "column_comparison": QualityDimension.CONSISTENCY,
    "total_equals_product": QualityDimension.CONSISTENCY,
    "max_age_days": QualityDimension.TIMELINESS,
    "reference_values": QualityDimension.ACCURACY,
}

COLUMN_REQUIRED_RULE_TYPES: frozenset[str] = frozenset(
    {
        "column_exists",
        "not_null",
        "unique_column",
        "numeric_range",
        "positive_values",
        "regex_match",
        "allowed_values",
        "expected_type",
        "date_format",
        "column_comparison",
        "total_equals_product",
        "max_age_days",
        "reference_values",
    }
)

VALID_COMPARISON_OPS: frozenset[str] = frozenset({"<", "<=", ">", ">=", "==", "!="})
VALID_EXPECTED_TYPES: frozenset[str] = frozenset({"integer", "float", "boolean", "datetime", "string"})


@dataclass(frozen=True)
class RuleSpec:
    """In-memory validation rule definition passed to custom and GX evaluators."""

    id: uuid.UUID | None
    name: str
    dimension: QualityDimension
    rule_type: str
    column_name: str | None
    config: dict[str, Any]
    severity: RuleSeverity
    weight: float
    enabled: bool = True


@dataclass(frozen=True)
class RuleCheckOutcome:
    """Outcome of evaluating one rule against a DataFrame."""

    rule_id: uuid.UUID | None
    rule_name: str
    dimension: QualityDimension
    severity: RuleSeverity
    weight: float
    status: CheckStatus
    failed_row_count: int
    details: dict[str, Any] = field(default_factory=dict)


def validate_rule_definition(
    *,
    name: str,
    dimension: QualityDimension,
    rule_type: str,
    column_name: str | None,
    config: dict[str, Any] | None,
    weight: float,
) -> dict[str, Any]:
    """Validate rule configuration before saving or executing."""
    cleaned_name = " ".join(name.split())
    if len(cleaned_name) < 2 or len(cleaned_name) > 200:
        raise QualityError("Rule name must be between 2 and 200 characters.", "invalid_rule")
    if rule_type not in RULE_TYPE_DIMENSIONS:
        raise QualityError(f"Unsupported rule type '{rule_type}'.", "invalid_rule")
    expected_dim = RULE_TYPE_DIMENSIONS[rule_type]
    if dimension != expected_dim:
        raise QualityError(
            f"Rule type '{rule_type}' belongs to dimension '{expected_dim.value}', not '{dimension.value}'.",
            "invalid_rule",
        )
    if weight <= 0 or weight > 100:
        raise QualityError("Rule weight must be greater than 0 and at most 100.", "invalid_rule")

    cfg = dict(config or {})
    if rule_type in COLUMN_REQUIRED_RULE_TYPES and not (column_name and column_name.strip()):
        raise QualityError(f"Rule type '{rule_type}' requires a target column name.", "invalid_rule")

    if rule_type == "not_null":
        max_null_pct = float(cfg.get("max_null_pct", 0.0))
        if max_null_pct < 0 or max_null_pct > 100:
            raise QualityError("max_null_pct must be between 0 and 100.", "invalid_rule")
    elif rule_type == "min_row_count":
        min_rows = int(cfg.get("min_rows", 1))
        if min_rows < 0:
            raise QualityError("min_rows must be non-negative.", "invalid_rule")
    elif rule_type == "numeric_range":
        min_v = cfg.get("min_value")
        max_v = cfg.get("max_value")
        if min_v is None and max_v is None:
            raise QualityError("numeric_range requires min_value, max_value, or both.", "invalid_rule")
        if min_v is not None and max_v is not None and float(min_v) > float(max_v):
            raise QualityError("min_value cannot exceed max_value.", "invalid_rule")
    elif rule_type == "regex_match":
        pattern = cfg.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise QualityError("regex_match requires a non-empty 'pattern'.", "invalid_rule")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise QualityError(f"Invalid regular expression: {exc}", "invalid_rule") from exc
    elif rule_type == "allowed_values":
        values = cfg.get("allowed_values")
        if not isinstance(values, list) or len(values) == 0:
            raise QualityError("allowed_values requires a non-empty list of allowed values.", "invalid_rule")
    elif rule_type == "expected_type":
        expected_type = str(cfg.get("expected_type", "")).lower()
        if expected_type not in VALID_EXPECTED_TYPES:
            raise QualityError(
                f"expected_type must be one of {', '.join(sorted(VALID_EXPECTED_TYPES))}.",
                "invalid_rule",
            )
    elif rule_type == "column_comparison":
        other_col = cfg.get("other_column")
        op = cfg.get("operator")
        if not isinstance(other_col, str) or not other_col.strip():
            raise QualityError("column_comparison requires 'other_column'.", "invalid_rule")
        if op not in VALID_COMPARISON_OPS:
            raise QualityError(
                f"operator must be one of {', '.join(sorted(VALID_COMPARISON_OPS))}.",
                "invalid_rule",
            )
    elif rule_type == "total_equals_product":
        left_col = cfg.get("left_column")
        right_col = cfg.get("right_column")
        if not isinstance(left_col, str) or not left_col.strip() or not isinstance(right_col, str) or not right_col.strip():
            raise QualityError("total_equals_product requires 'left_column' and 'right_column'.", "invalid_rule")
        tol = float(cfg.get("tolerance", 0.01))
        if tol < 0:
            raise QualityError("tolerance must be non-negative.", "invalid_rule")
    elif rule_type == "max_age_days":
        days = float(cfg.get("max_age_days", 30))
        if days <= 0:
            raise QualityError("max_age_days must be greater than 0.", "invalid_rule")

    return cfg


def evaluate_rule_custom(
    df: pd.DataFrame,
    rule: RuleSpec,
    *,
    reference_time: datetime | None = None,
) -> RuleCheckOutcome:
    """Evaluate a single `RuleSpec` against `df` using custom Python/Pandas checks."""
    if not rule.enabled:
        return _outcome(rule, CheckStatus.SKIPPED, 0, {"engine": "custom_python", "reason": "Rule is disabled."})

    # Accuracy requires trusted reference data; never fabricate an accuracy result.
    if rule.rule_type == "reference_values":
        ref_vals = rule.config.get("reference_values")
        if not isinstance(ref_vals, list) or len(ref_vals) == 0:
            return _outcome(
                rule,
                CheckStatus.UNAVAILABLE,
                0,
                {
                    "engine": "custom_python",
                    "reason": "Trusted reference data is not configured; accuracy cannot be claimed.",
                },
            )

    row_count = int(len(df))
    if row_count == 0:
        return _outcome(
            rule,
            _failure_status(rule.severity),
            0,
            {"engine": "custom_python", "reason": "Dataset is empty (0 rows).", "row_count": 0},
        )

    if rule.rule_type == "min_row_count":
        min_rows = int(rule.config.get("min_rows", 1))
        if row_count >= min_rows:
            return _outcome(
                rule,
                CheckStatus.PASSED,
                0,
                {"engine": "custom_python", "row_count": row_count, "min_rows": min_rows},
            )
        return _outcome(
            rule,
            _failure_status(rule.severity),
            row_count,
            {"engine": "custom_python", "row_count": row_count, "min_rows": min_rows, "reason": "Row count below threshold."},
        )

    if rule.rule_type == "no_duplicate_rows":
        subset = rule.config.get("subset")
        if subset:
            missing_cols = [c for c in subset if c not in df.columns]
            if missing_cols:
                return _unavailable(rule, f"Missing column(s): {', '.join(missing_cols)}")
        dup_mask = _safe_duplicated(df, subset=subset)
        return _mask_to_outcome(rule, df, dup_mask, subset or list(df.columns[:6]), {"subset": subset})

    # All remaining rule types require rule.column_name
    col = rule.column_name or ""
    if rule.rule_type == "column_exists":
        if col in df.columns:
            return _outcome(rule, CheckStatus.PASSED, 0, {"engine": "custom_python", "column": col})
        return _outcome(
            rule,
            _failure_status(rule.severity),
            0,
            {"engine": "custom_python", "column": col, "reason": f"Required column '{col}' is missing."},
        )

    if col not in df.columns:
        return _unavailable(rule, f"Column '{col}' does not exist in dataset.")

    series = df[col]

    if rule.rule_type == "not_null":
        null_mask = series.isna()
        null_count = int(null_mask.sum())
        null_pct = round((null_count / row_count) * 100.0, 2)
        max_null_pct = float(rule.config.get("max_null_pct", 0.0))
        if null_pct <= max_null_pct:
            return _outcome(
                rule,
                CheckStatus.PASSED,
                0,
                {"engine": "custom_python", "null_count": null_count, "null_pct": null_pct, "max_null_pct": max_null_pct},
            )
        return _mask_to_outcome(
            rule,
            df,
            null_mask,
            [col],
            {"null_count": null_count, "null_pct": null_pct, "max_null_pct": max_null_pct},
        )

    if rule.rule_type == "unique_column":
        allow_nulls = bool(rule.config.get("allow_nulls", True))
        if allow_nulls:
            dup_mask = series.notna() & series.duplicated(keep=False)
        else:
            dup_mask = series.isna() | series.duplicated(keep=False)
        return _mask_to_outcome(rule, df, dup_mask, [col], {"allow_nulls": allow_nulls})

    if rule.rule_type == "numeric_range":
        min_v = rule.config.get("min_value")
        max_v = rule.config.get("max_value")
        non_null = series.notna()
        numeric = pd.to_numeric(series, errors="coerce")
        bad_mask = non_null & numeric.isna()
        if min_v is not None:
            bad_mask = bad_mask | (non_null & (numeric < float(min_v)))
        if max_v is not None:
            bad_mask = bad_mask | (non_null & (numeric > float(max_v)))
        return _mask_to_outcome(rule, df, bad_mask, [col], {"min_value": min_v, "max_value": max_v})

    if rule.rule_type == "positive_values":
        allow_zero = bool(rule.config.get("allow_zero", False))
        non_null = series.notna()
        numeric = pd.to_numeric(series, errors="coerce")
        bad_mask = non_null & numeric.isna()
        if allow_zero:
            bad_mask = bad_mask | (non_null & (numeric < 0))
        else:
            bad_mask = bad_mask | (non_null & (numeric <= 0))
        return _mask_to_outcome(rule, df, bad_mask, [col], {"allow_zero": allow_zero})

    if rule.rule_type == "regex_match":
        pattern = str(rule.config["pattern"])
        non_null = series.notna()
        as_str = series.astype(str)
        matches = as_str.str.match(pattern, na=False)
        bad_mask = non_null & (~matches)
        return _mask_to_outcome(rule, df, bad_mask, [col], {"pattern": pattern})

    if rule.rule_type in {"allowed_values", "reference_values"}:
        key = "reference_values" if rule.rule_type == "reference_values" else "allowed_values"
        allowed = rule.config[key]
        case_sensitive = bool(rule.config.get("case_sensitive", True))
        non_null = series.notna()
        if case_sensitive:
            allowed_set = {str(v) for v in allowed}
            bad_mask = non_null & (~series.astype(str).isin(allowed_set))
        else:
            allowed_set = {str(v).strip().lower() for v in allowed}
            bad_mask = non_null & (~series.astype(str).str.strip().str.lower().isin(allowed_set))
        return _mask_to_outcome(rule, df, bad_mask, [col], {key: allowed[:20], "case_sensitive": case_sensitive})

    if rule.rule_type == "expected_type":
        expected = str(rule.config["expected_type"]).lower()
        bad_mask = _type_mismatch_mask(series, expected)
        return _mask_to_outcome(rule, df, bad_mask, [col], {"expected_type": expected})

    if rule.rule_type == "date_format":
        fmt = rule.config.get("date_format")
        non_null = series.notna()
        if pd.api.types.is_datetime64_any_dtype(series):
            bad_mask = pd.Series(False, index=df.index)
        else:
            parsed = pd.to_datetime(series, format=fmt if fmt else "mixed", errors="coerce")
            bad_mask = non_null & parsed.isna()
        return _mask_to_outcome(rule, df, bad_mask, [col], {"date_format": fmt or "auto"})

    if rule.rule_type == "column_comparison":
        other_col = str(rule.config["other_column"])
        op = str(rule.config["operator"])
        if other_col not in df.columns:
            return _unavailable(rule, f"Comparison column '{other_col}' does not exist in dataset.")
        bad_mask = _column_comparison_failure_mask(series, df[other_col], op)
        return _mask_to_outcome(rule, df, bad_mask, [col, other_col], {"other_column": other_col, "operator": op})

    if rule.rule_type == "total_equals_product":
        left_col = str(rule.config["left_column"])
        right_col = str(rule.config["right_column"])
        tol = float(rule.config.get("tolerance", 0.01))
        for req in (left_col, right_col):
            if req not in df.columns:
                return _unavailable(rule, f"Required column '{req}' does not exist in dataset.")
        both_valid = series.notna() & df[left_col].notna() & df[right_col].notna()
        target_num = pd.to_numeric(series, errors="coerce")
        left_num = pd.to_numeric(df[left_col], errors="coerce")
        right_num = pd.to_numeric(df[right_col], errors="coerce")
        unparseable = both_valid & (target_num.isna() | left_num.isna() | right_num.isna())
        mismatch = both_valid & ((target_num - (left_num * right_num)).abs() > tol)
        bad_mask = unparseable | mismatch
        return _mask_to_outcome(
            rule,
            df,
            bad_mask,
            [col, left_col, right_col],
            {"left_column": left_col, "right_column": right_col, "tolerance": tol},
        )

    if rule.rule_type == "max_age_days":
        max_days = float(rule.config.get("max_age_days", 30))
        allow_future = bool(rule.config.get("allow_future", False))
        now = reference_time or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        cutoff = now - timedelta(days=max_days)

        non_null = series.notna()
        parsed = pd.to_datetime(series, errors="coerce", utc=True, format="mixed")
        bad_mask = non_null & parsed.isna()
        bad_mask = bad_mask | (non_null & (parsed < pd.Timestamp(cutoff)))
        if not allow_future:
            bad_mask = bad_mask | (non_null & (parsed > pd.Timestamp(now)))
        return _mask_to_outcome(
            rule,
            df,
            bad_mask,
            [col],
            {"max_age_days": max_days, "allow_future": allow_future, "cutoff": cutoff.isoformat()},
        )

    return _unavailable(rule, f"Unsupported rule type '{rule.rule_type}'.")


def _failure_status(severity: RuleSeverity) -> CheckStatus:
    if severity == RuleSeverity.CRITICAL:
        return CheckStatus.FAILED
    return CheckStatus.WARNING


def _unavailable(rule: RuleSpec, reason: str) -> RuleCheckOutcome:
    return _outcome(rule, CheckStatus.UNAVAILABLE, 0, {"engine": "custom_python", "reason": reason})


def _outcome(
    rule: RuleSpec,
    status: CheckStatus,
    failed_row_count: int,
    details: dict[str, Any],
) -> RuleCheckOutcome:
    return RuleCheckOutcome(
        rule_id=rule.id,
        rule_name=rule.name,
        dimension=rule.dimension,
        severity=rule.severity,
        weight=rule.weight,
        status=status,
        failed_row_count=failed_row_count,
        details=details,
    )


def _mask_to_outcome(
    rule: RuleSpec,
    df: pd.DataFrame,
    bad_mask: pd.Series,
    sample_columns: list[str],
    extra_details: dict[str, Any],
) -> RuleCheckOutcome:
    failed_count = int(bad_mask.sum())
    details: dict[str, Any] = {"engine": "custom_python", **extra_details}
    if rule.severity == RuleSeverity.INFO and failed_count > 0:
        details["informational"] = True

    if failed_count == 0:
        return _outcome(rule, CheckStatus.PASSED, 0, details)

    samples = extract_failed_samples(df, bad_mask, sample_columns)
    details["failed_samples"] = samples
    details["sample_limit"] = MAX_FAILED_ROW_SAMPLES
    return _outcome(rule, _failure_status(rule.severity), failed_count, details)


def extract_failed_samples(
    df: pd.DataFrame,
    bad_mask: pd.Series,
    columns: list[str],
    *,
    limit: int = MAX_FAILED_ROW_SAMPLES,
) -> list[dict[str, Any]]:
    """Capture bounded failed-row indices and relevant column values."""
    cols = [c for c in columns if c in df.columns][:8]
    failing = df.loc[bad_mask, cols].head(limit)
    samples: list[dict[str, Any]] = []
    for row_idx, row in failing.iterrows():
        values: dict[str, Any] = {}
        for col in cols:
            val = row[col]
            if pd.isna(val):
                values[col] = None
            elif hasattr(val, "isoformat"):
                values[col] = val.isoformat()
            elif hasattr(val, "item"):
                values[col] = val.item()
            else:
                values[col] = str(val) if isinstance(val, (dict, list)) else val
        samples.append({"row_index": int(row_idx) if isinstance(row_idx, (int,)) else str(row_idx), "values": values})
    return samples


def _safe_duplicated(df: pd.DataFrame, *, subset: list[str] | None) -> pd.Series:
    try:
        return df.duplicated(subset=subset, keep=False)
    except TypeError:
        target = df[subset] if subset else df
        normalized = target.apply(lambda col: col.map(lambda v: str(v) if isinstance(v, (dict, list, set)) else v))
        return normalized.duplicated(keep=False)


def _type_mismatch_mask(series: pd.Series, expected: str) -> pd.Series:
    non_null = series.notna()
    if expected == "string":
        return pd.Series(False, index=series.index)
    if expected == "boolean":
        if pd.api.types.is_bool_dtype(series):
            return pd.Series(False, index=series.index)
        lowered = series.astype(str).str.strip().str.lower()
        return non_null & (~lowered.isin({"true", "false"}))
    if expected in {"integer", "float"}:
        if pd.api.types.is_bool_dtype(series):
            return non_null
        num = pd.to_numeric(series, errors="coerce")
        if expected == "float":
            return non_null & num.isna()
        return non_null & (num.isna() | ((num % 1) != 0))
    if expected == "datetime":
        if pd.api.types.is_datetime64_any_dtype(series):
            return pd.Series(False, index=series.index)
        dt = pd.to_datetime(series, errors="coerce", format="mixed")
        return non_null & dt.isna()
    return pd.Series(False, index=series.index)


def _column_comparison_failure_mask(left: pd.Series, right: pd.Series, op: str) -> pd.Series:
    both = left.notna() & right.notna()
    left_num = pd.to_numeric(left, errors="coerce")
    right_num = pd.to_numeric(right, errors="coerce")
    if left_num[both].notna().all() and right_num[both].notna().all():
        a, b = left_num, right_num
    else:
        left_dt = pd.to_datetime(left, errors="coerce", format="mixed")
        right_dt = pd.to_datetime(right, errors="coerce", format="mixed")
        if left_dt[both].notna().all() and right_dt[both].notna().all():
            a, b = left_dt, right_dt
        else:
            a, b = left.astype(str), right.astype(str)

    if op == "<":
        ok = a < b
    elif op == "<=":
        ok = a <= b
    elif op == ">":
        ok = a > b
    elif op == ">=":
        ok = a >= b
    elif op == "==":
        ok = a == b
    else:
        ok = a != b
    return both & (~ok)
