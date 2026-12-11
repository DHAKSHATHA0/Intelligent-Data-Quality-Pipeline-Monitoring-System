"""Individual data cleaning operations operating on isolated working DataFrames."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from backend.services.errors import CleaningError

MAX_INVALID_SAMPLES = 25

SUPPORTED_OPERATIONS: tuple[str, ...] = (
    "handle_missing",
    "remove_duplicates",
    "convert_types",
    "clean_strings",
    "standardize_dates",
    "handle_outliers",
)

MISSING_STRATEGIES: frozenset[str] = frozenset(
    {"drop_rows", "drop_columns", "mean", "median", "mode", "constant", "ffill", "bfill"}
)
TARGET_TYPES: frozenset[str] = frozenset({"numeric", "integer", "float", "datetime", "string"})
CASE_MODES: frozenset[str] = frozenset({"lower", "upper", "title"})
OUTLIER_METHODS: frozenset[str] = frozenset({"iqr", "zscore"})
OUTLIER_ACTIONS: frozenset[str] = frozenset({"cap", "remove"})


@dataclass(frozen=True)
class OperationSpec:
    """Declarative specification for one cleaning step."""

    operation_type: str
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OperationOutcome:
    """Result returned by `apply_operation`."""

    dataframe: pd.DataFrame
    rows_affected: int
    summary: str
    warnings: list[str] = field(default_factory=list)
    invalid_samples: list[dict[str, Any]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


def is_risky_operation(op: OperationSpec) -> bool:
    """Identify operations that remove rows, drop columns, or remove outliers."""
    if op.operation_type == "remove_duplicates":
        return True
    if op.operation_type == "handle_missing" and op.config.get("strategy") in {"drop_rows", "drop_columns"}:
        return True
    if op.operation_type == "handle_outliers" and op.config.get("action") == "remove":
        return True
    return False


def validate_operations(operations: list[OperationSpec]) -> None:
    """Validate operation list before previewing or executing."""
    if not operations:
        raise CleaningError("Add at least one cleaning operation.", "empty_pipeline")

    for idx, op in enumerate(operations, start=1):
        if op.operation_type not in SUPPORTED_OPERATIONS:
            raise CleaningError(
                f"Step {idx}: unsupported operation '{op.operation_type}'.",
                "invalid_operation",
            )
        cfg = op.config

        if op.operation_type == "handle_missing":
            strategy = str(cfg.get("strategy", "")).lower()
            if strategy not in MISSING_STRATEGIES:
                raise CleaningError(f"Step {idx}: unsupported missing strategy '{strategy}'.", "invalid_operation")
            if strategy in {"mean", "median", "mode", "constant", "ffill", "bfill"}:
                cols = _get_columns(cfg)
                if not cols:
                    raise CleaningError(f"Step {idx}: select at least one column for '{strategy}'.", "invalid_operation")
            if strategy == "constant" and cfg.get("fill_value") is None:
                raise CleaningError(f"Step {idx}: provide a constant fill value.", "invalid_operation")
            if strategy == "drop_columns":
                pct = float(cfg.get("max_missing_pct", 50.0))
                if pct < 0 or pct > 100:
                    raise CleaningError(f"Step {idx}: max_missing_pct must be between 0 and 100.", "invalid_operation")

        elif op.operation_type == "remove_duplicates":
            keep = cfg.get("keep", "first")
            if keep not in {"first", "last", False, "none"}:
                raise CleaningError(f"Step {idx}: keep must be 'first', 'last', or 'none'.", "invalid_operation")

        elif op.operation_type == "convert_types":
            cols = _get_columns(cfg)
            target_type = str(cfg.get("target_type", "")).lower()
            on_error = str(cfg.get("on_error", "coerce")).lower()
            if not cols:
                raise CleaningError(f"Step {idx}: select at least one column to convert.", "invalid_operation")
            if target_type not in TARGET_TYPES:
                raise CleaningError(f"Step {idx}: unsupported target_type '{target_type}'.", "invalid_operation")
            if on_error not in {"coerce", "fail"}:
                raise CleaningError(f"Step {idx}: on_error must be 'coerce' or 'fail'.", "invalid_operation")

        elif op.operation_type == "clean_strings":
            cols = _get_columns(cfg)
            if not cols:
                raise CleaningError(f"Step {idx}: select at least one column for string cleaning.", "invalid_operation")
            case_mode = cfg.get("case_mode")
            if case_mode is not None and str(case_mode).lower() not in CASE_MODES:
                raise CleaningError(f"Step {idx}: unsupported case_mode '{case_mode}'.", "invalid_operation")

        elif op.operation_type == "standardize_dates":
            cols = _get_columns(cfg)
            if not cols:
                raise CleaningError(f"Step {idx}: select at least one date column.", "invalid_operation")
            output_fmt = str(cfg.get("output_format", "%Y-%m-%d")).strip()
            if not output_fmt:
                raise CleaningError(f"Step {idx}: output_format cannot be empty.", "invalid_operation")
            on_error = str(cfg.get("on_error", "coerce")).lower()
            if on_error not in {"coerce", "fail"}:
                raise CleaningError(f"Step {idx}: on_error must be 'coerce' or 'fail'.", "invalid_operation")

        elif op.operation_type == "handle_outliers":
            cols = _get_columns(cfg)
            method = str(cfg.get("method", "iqr")).lower()
            action = str(cfg.get("action", "cap")).lower()
            threshold = float(cfg.get("threshold", 1.5 if method == "iqr" else 3.0))
            if not cols:
                raise CleaningError(f"Step {idx}: select at least one numeric column.", "invalid_operation")
            if method not in OUTLIER_METHODS:
                raise CleaningError(f"Step {idx}: method must be 'iqr' or 'zscore'.", "invalid_operation")
            if action not in OUTLIER_ACTIONS:
                raise CleaningError(f"Step {idx}: action must be 'cap' or 'remove'.", "invalid_operation")
            if threshold <= 0:
                raise CleaningError(f"Step {idx}: threshold must be greater than 0.", "invalid_operation")


def apply_operation(
    df: pd.DataFrame,
    op: OperationSpec,
    *,
    enforce_outlier_approval: bool = True,
) -> OperationOutcome:
    """Execute one validated cleaning step on `df` and return the updated DataFrame."""
    if op.operation_type == "handle_missing":
        return _handle_missing(df, op.config)
    if op.operation_type == "remove_duplicates":
        return _remove_duplicates(df, op.config)
    if op.operation_type == "convert_types":
        return _convert_types(df, op.config)
    if op.operation_type == "clean_strings":
        return _clean_strings(df, op.config)
    if op.operation_type == "standardize_dates":
        return _standardize_dates(df, op.config)
    if op.operation_type == "handle_outliers":
        return _handle_outliers(df, op.config, enforce_approval=enforce_outlier_approval)
    raise CleaningError(f"Unsupported operation '{op.operation_type}'.", "invalid_operation")


def _handle_missing(df: pd.DataFrame, cfg: dict[str, Any]) -> OperationOutcome:
    strategy = str(cfg["strategy"]).lower()
    cols = _get_columns(cfg)
    _require_columns_exist(df, cols)

    if strategy == "drop_rows":
        how = str(cfg.get("how", "any")).lower()
        target_cols = cols or list(df.columns)
        if not target_cols or len(df) == 0:
            return OperationOutcome(df, 0, "No rows removed.")
        before_rows = len(df)
        out = df.dropna(subset=target_cols, how="all" if how == "all" else "any")
        removed = before_rows - len(out)
        return OperationOutcome(
            out,
            removed,
            f"Dropped {removed} row(s) with missing values ({how}).",
            details={"rows_removed": removed, "columns": target_cols},
        )

    if strategy == "drop_columns":
        max_pct = float(cfg.get("max_missing_pct", 50.0))
        candidate_cols = cols or list(df.columns)
        if len(df) == 0 or not candidate_cols:
            return OperationOutcome(df, 0, "No columns dropped.")
        to_drop = [
            col for col in candidate_cols
            if (float(df[col].isna().sum()) / len(df)) * 100.0 >= max_pct
        ]
        if not to_drop:
            return OperationOutcome(df, 0, f"No columns met >= {max_pct}% missing threshold.")
        if len(to_drop) == len(df.columns):
            raise CleaningError("Cannot drop every column in the dataset.", "destructive_operation")
        out = df.drop(columns=to_drop)
        return OperationOutcome(
            out,
            len(df),
            f"Dropped {len(to_drop)} column(s) with >= {max_pct}% missing values: {', '.join(to_drop)}.",
            details={"columns_dropped": to_drop},
        )

    out = df.copy()
    affected_mask = pd.Series(False, index=out.index)
    warnings: list[str] = []

    if strategy in {"mean", "median"}:
        for col in cols:
            if pd.api.types.is_bool_dtype(out[col]):
                raise CleaningError(f"Column '{col}' is boolean; cannot apply {strategy} imputation.", "invalid_column_type")
            numeric = pd.to_numeric(out[col], errors="coerce")
            non_null_orig = out[col].notna()
            non_numeric = non_null_orig & numeric.isna()
            if non_numeric.any():
                raise CleaningError(
                    f"Column '{col}' contains non-numeric values; cannot compute {strategy}.",
                    "invalid_column_type",
                )
            valid = numeric.dropna()
            if valid.empty:
                raise CleaningError(f"Column '{col}' has no non-null values for {strategy} imputation.", "empty_column")
            fill_val = float(valid.mean()) if strategy == "mean" else float(valid.median())
            missing_mask = out[col].isna()
            if missing_mask.any():
                out[col] = numeric.fillna(fill_val)
                affected_mask = affected_mask | missing_mask
        affected = int(affected_mask.sum())
        return OperationOutcome(out, affected, f"Applied {strategy} imputation across {affected} row(s).")

    if strategy == "mode":
        for col in cols:
            modes = out[col].dropna().mode()
            if modes.empty:
                raise CleaningError(f"Column '{col}' has no non-null values for mode imputation.", "empty_column")
            fill_val = modes.iloc[0]
            missing_mask = out[col].isna()
            if missing_mask.any():
                out[col] = out[col].fillna(fill_val)
                affected_mask = affected_mask | missing_mask
        affected = int(affected_mask.sum())
        return OperationOutcome(out, affected, f"Applied mode imputation across {affected} row(s).")

    if strategy == "constant":
        fill_val = cfg["fill_value"]
        for col in cols:
            missing_mask = out[col].isna()
            if missing_mask.any():
                if pd.api.types.is_numeric_dtype(out[col]) and isinstance(fill_val, str):
                    try:
                        coerced = float(fill_val) if "." in fill_val else int(fill_val)
                    except ValueError:
                        out[col] = out[col].astype(object)
                        coerced = fill_val
                    out[col] = out[col].fillna(coerced)
                else:
                    out[col] = out[col].fillna(fill_val)
                affected_mask = affected_mask | missing_mask
        affected = int(affected_mask.sum())
        return OperationOutcome(out, affected, f"Filled {affected} row(s) with constant value.")

    # ffill / bfill
    limit = cfg.get("limit")
    limit_int = int(limit) if limit is not None and int(limit) > 0 else None
    for col in cols:
        before_col = out[col]
        filled = before_col.ffill(limit=limit_int) if strategy == "ffill" else before_col.bfill(limit=limit_int)
        changed = before_col.isna() & filled.notna()
        out[col] = filled
        affected_mask = affected_mask | changed
        remaining_nulls = int(filled.isna().sum())
        if remaining_nulls > 0:
            warnings.append(f"Column '{col}' still has {remaining_nulls} missing value(s) after {strategy}.")
    affected = int(affected_mask.sum())
    return OperationOutcome(out, affected, f"Applied {strategy} across {affected} row(s).", warnings=warnings)


def _remove_duplicates(df: pd.DataFrame, cfg: dict[str, Any]) -> OperationOutcome:
    subset = _get_columns(cfg) or None
    if subset:
        _require_columns_exist(df, subset)
    keep_raw = cfg.get("keep", "first")
    keep: str | bool = False if keep_raw in {False, "none"} else str(keep_raw)
    if len(df) == 0:
        return OperationOutcome(df, 0, "No duplicate rows found in empty dataset.")
    try:
        dup_mask = df.duplicated(subset=subset, keep=keep)
    except TypeError:
        target = df[subset] if subset else df
        normalized = target.apply(lambda col: col.map(lambda v: str(v) if isinstance(v, (dict, list, set)) else v))
        dup_mask = normalized.duplicated(keep=keep)
    removed = int(dup_mask.sum())
    out = df.loc[~dup_mask].copy()
    return OperationOutcome(
        out,
        removed,
        f"Removed {removed} duplicate row(s) (keep={keep_raw}).",
        details={"rows_removed": removed, "subset": subset},
    )


def _convert_types(df: pd.DataFrame, cfg: dict[str, Any]) -> OperationOutcome:
    cols = _get_columns(cfg)
    _require_columns_exist(df, cols)
    target_type = str(cfg["target_type"]).lower()
    on_error = str(cfg.get("on_error", "coerce")).lower()
    date_fmt = cfg.get("date_format")

    out = df.copy()
    affected_mask = pd.Series(False, index=out.index)
    all_invalid: list[dict[str, Any]] = []
    warnings: list[str] = []

    for col in cols:
        series = out[col]
        non_null = series.notna()
        if target_type == "string":
            converted = series.where(series.isna(), series.astype(str))
            changed = non_null & (series.astype(str) != converted.astype(str))
            out[col] = converted
            affected_mask = affected_mask | non_null
            continue

        if target_type in {"numeric", "float", "integer"}:
            if pd.api.types.is_bool_dtype(series):
                raise CleaningError(f"Column '{col}' is boolean; cannot safely convert to {target_type}.", "conversion_failed")
            stripped = series.where(series.isna(), series.astype(str).str.strip())
            coerced = pd.to_numeric(stripped, errors="coerce")
            invalid_mask = non_null & coerced.isna()
            if target_type == "integer":
                non_int = non_null & coerced.notna() & ((coerced % 1) != 0)
                invalid_mask = invalid_mask | non_int

            invalid_count = int(invalid_mask.sum())
            if invalid_count > 0:
                samples = _sample_invalid_values(series, invalid_mask, col)
                all_invalid.extend(samples)
                if on_error == "fail":
                    raise CleaningError(
                        f"Column '{col}' has {invalid_count} value(s) incompatible with '{target_type}'.",
                        "conversion_failed",
                    )
                warnings.append(f"Column '{col}': {invalid_count} unparseable value(s) coerced to null.")

            if target_type == "integer":
                valid_vals = coerced.where(~invalid_mask, np.nan)
                out[col] = valid_vals.astype("Int64")
            else:
                out[col] = coerced.astype("float64")
            affected_mask = affected_mask | non_null
            continue

        if target_type == "datetime":
            fmt = date_fmt if date_fmt else "mixed"
            parsed = pd.to_datetime(series, format=fmt, errors="coerce")
            invalid_mask = non_null & parsed.isna()
            invalid_count = int(invalid_mask.sum())
            if invalid_count > 0:
                samples = _sample_invalid_values(series, invalid_mask, col)
                all_invalid.extend(samples)
                if on_error == "fail":
                    raise CleaningError(
                        f"Column '{col}' has {invalid_count} invalid datetime value(s).",
                        "conversion_failed",
                    )
                warnings.append(f"Column '{col}': {invalid_count} invalid datetime value(s) coerced to null.")
            out[col] = parsed
            affected_mask = affected_mask | non_null

    affected = int(affected_mask.sum())
    return OperationOutcome(
        out,
        affected,
        f"Converted {', '.join(cols)} to {target_type} ({affected} non-null row(s) processed).",
        warnings=warnings,
        invalid_samples=all_invalid[:MAX_INVALID_SAMPLES],
    )


def _clean_strings(df: pd.DataFrame, cfg: dict[str, Any]) -> OperationOutcome:
    cols = _get_columns(cfg)
    _require_columns_exist(df, cols)
    strip_ws = bool(cfg.get("strip_whitespace", True))
    case_mode = str(cfg["case_mode"]).lower() if cfg.get("case_mode") else None
    empty_to_null = bool(cfg.get("empty_to_null", True))
    replace_from = cfg.get("replace_from")
    replace_to = str(cfg.get("replace_to", ""))
    replace_regex = bool(cfg.get("replace_regex", False))
    standardize_cats = bool(cfg.get("standardize_categories", False))

    out = df.copy()
    affected_mask = pd.Series(False, index=out.index)

    for col in cols:
        series = out[col]
        non_null = series.notna()
        if not non_null.any():
            continue

        orig_str = series.where(series.isna(), series.astype(str))
        cleaned = orig_str.copy()

        if replace_from:
            cleaned = cleaned.where(
                series.isna(),
                cleaned.astype(str).str.replace(str(replace_from), replace_to, regex=replace_regex),
            )
        if strip_ws:
            cleaned = cleaned.where(series.isna(), cleaned.astype(str).str.strip())
        if standardize_cats:
            cleaned = cleaned.where(
                series.isna(),
                cleaned.astype(str).map(lambda val: " ".join(val.split())),
            )
        if case_mode == "lower":
            cleaned = cleaned.where(series.isna(), cleaned.astype(str).str.lower())
        elif case_mode == "upper":
            cleaned = cleaned.where(series.isna(), cleaned.astype(str).str.upper())
        elif case_mode == "title":
            cleaned = cleaned.where(series.isna(), cleaned.astype(str).str.title())
        if empty_to_null:
            is_blank = non_null & (cleaned.astype(str).str.strip() == "")
            cleaned = cleaned.mask(is_blank, np.nan)

        changed = (orig_str.fillna("__NULL__") != cleaned.fillna("__NULL__"))
        out[col] = cleaned
        affected_mask = affected_mask | changed

    affected = int(affected_mask.sum())
    return OperationOutcome(
        out,
        affected,
        f"Cleaned strings in {', '.join(cols)} ({affected} row(s) modified).",
    )


def _standardize_dates(df: pd.DataFrame, cfg: dict[str, Any]) -> OperationOutcome:
    cols = _get_columns(cfg)
    _require_columns_exist(df, cols)
    input_fmt = cfg.get("input_format") or "mixed"
    output_fmt = str(cfg.get("output_format", "%Y-%m-%d"))
    on_error = str(cfg.get("on_error", "coerce")).lower()

    out = df.copy()
    affected_mask = pd.Series(False, index=out.index)
    all_invalid: list[dict[str, Any]] = []
    warnings: list[str] = []

    for col in cols:
        series = out[col]
        non_null = series.notna()
        parsed = pd.to_datetime(series, format=input_fmt, errors="coerce")
        invalid_mask = non_null & parsed.isna()
        invalid_count = int(invalid_mask.sum())
        if invalid_count > 0:
            all_invalid.extend(_sample_invalid_values(series, invalid_mask, col))
            if on_error == "fail":
                raise CleaningError(
                    f"Column '{col}' has {invalid_count} invalid date(s).",
                    "invalid_dates",
                )
            warnings.append(f"Column '{col}': {invalid_count} invalid date(s) set to null.")

        formatted = parsed.dt.strftime(output_fmt)
        formatted = formatted.where(parsed.notna(), np.nan)
        out[col] = formatted
        affected_mask = affected_mask | non_null

    affected = int(affected_mask.sum())
    return OperationOutcome(
        out,
        affected,
        f"Standardized date format to '{output_fmt}' on {', '.join(cols)} ({affected} row(s) processed).",
        warnings=warnings,
        invalid_samples=all_invalid[:MAX_INVALID_SAMPLES],
    )


def _handle_outliers(
    df: pd.DataFrame,
    cfg: dict[str, Any],
    *,
    enforce_approval: bool,
) -> OperationOutcome:
    cols = _get_columns(cfg)
    _require_columns_exist(df, cols)
    method = str(cfg.get("method", "iqr")).lower()
    action = str(cfg.get("action", "cap")).lower()
    threshold = float(cfg.get("threshold", 1.5 if method == "iqr" else 3.0))

    if action == "remove" and enforce_approval and not bool(cfg.get("allow_outlier_removal", False)):
        raise CleaningError(
            "Outlier row removal requires explicit confirmation because statistical outliers are not necessarily data errors.",
            "outlier_removal_unapproved",
        )

    out = df.copy()
    outlier_mask_total = pd.Series(False, index=out.index)
    bounds_info: dict[str, dict[str, float]] = {}

    for col in cols:
        if pd.api.types.is_bool_dtype(out[col]):
            raise CleaningError(f"Column '{col}' is boolean; cannot apply outlier handling.", "invalid_column_type")
        numeric = pd.to_numeric(out[col], errors="coerce")
        non_null = out[col].notna()
        if (non_null & numeric.isna()).any():
            raise CleaningError(
                f"Column '{col}' contains non-numeric values; cannot compute {method} bounds.",
                "invalid_column_type",
            )
        valid = numeric[np.isfinite(numeric)].dropna()
        if valid.empty:
            continue

        if method == "iqr":
            q1 = float(np.percentile(valid, 25))
            q3 = float(np.percentile(valid, 75))
            iqr = q3 - q1
            lower = q1 - threshold * iqr
            upper = q3 + threshold * iqr
        else:
            mean = float(np.mean(valid))
            std = float(np.std(valid, ddof=1)) if len(valid) > 1 else 0.0
            if std == 0.0:
                lower = mean
                upper = mean
            else:
                lower = mean - threshold * std
                upper = mean + threshold * std

        bounds_info[col] = {"lower": round(lower, 6), "upper": round(upper, 6)}
        col_outliers = non_null & ((numeric < lower) | (numeric > upper))
        outlier_mask_total = outlier_mask_total | col_outliers

        if action == "cap" and col_outliers.any():
            out[col] = numeric.clip(lower=lower, upper=upper)

    affected = int(outlier_mask_total.sum())
    if action == "remove" and affected > 0:
        out = out.loc[~outlier_mask_total].copy()
        summary = f"Removed {affected} outlier row(s) via {method.upper()} (threshold={threshold})."
    else:
        summary = f"Capped {affected} outlier row(s) via {method.upper()} (threshold={threshold})."

    return OperationOutcome(
        out,
        affected,
        summary,
        details={"method": method, "action": action, "threshold": threshold, "bounds": bounds_info},
    )


def _get_columns(cfg: dict[str, Any]) -> list[str]:
    if "columns" in cfg and cfg["columns"]:
        return [str(c).strip() for c in cfg["columns"] if str(c).strip()]
    if "column" in cfg and cfg["column"]:
        return [str(cfg["column"]).strip()]
    return []


def _require_columns_exist(df: pd.DataFrame, cols: list[str]) -> None:
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise CleaningError(f"Column(s) not found in dataset: {', '.join(missing)}.", "missing_column")


def _sample_invalid_values(series: pd.Series, bad_mask: pd.Series, col: str) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for idx, val in series.loc[bad_mask].head(MAX_INVALID_SAMPLES).items():
        if isinstance(val, datetime):
            rendered = val.isoformat()
        else:
            rendered = str(val)
        samples.append(
            {
                "row_index": int(idx) if isinstance(idx, (int, np.integer)) else str(idx),
                "column": col,
                "value": rendered,
            }
        )
    return samples
