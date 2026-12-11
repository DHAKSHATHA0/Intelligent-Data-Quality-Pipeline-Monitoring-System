"""Multi-step cleaning pipeline orchestration with preview and rollback-safe execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from backend.cleaning.operations import (
    OperationSpec,
    apply_operation,
    is_risky_operation,
    validate_operations,
)
from backend.database.models import RunStatus
from backend.services.errors import CleaningError


@dataclass(frozen=True)
class OperationReport:
    sequence: int
    operation_type: str
    config: dict[str, Any]
    status: RunStatus
    rows_in: int
    rows_out: int
    rows_affected: int
    summary: str
    warnings: list[str] = field(default_factory=list)
    invalid_samples: list[dict[str, Any]] = field(default_factory=list)
    error_message: str | None = None


@dataclass(frozen=True)
class CleaningPreviewResult:
    rows_in: int
    rows_out: int
    rows_removed: int
    rows_modified: int
    columns_in: int
    columns_out: int
    columns_removed: list[str]
    missing_cells_before: int
    missing_cells_after: int
    duplicate_rows_before: int
    duplicate_rows_after: int
    has_risky_operations: bool
    requires_outlier_approval: bool
    operation_reports: tuple[OperationReport, ...]
    preview_rows: list[dict[str, Any]]
    preview_columns: tuple[str, ...]


@dataclass(frozen=True)
class CleaningExecutionResult:
    cleaned_df: pd.DataFrame
    rows_in: int
    rows_out: int
    rows_removed: int
    rows_modified: int
    columns_in: int
    columns_out: int
    columns_removed: list[str]
    missing_cells_before: int
    missing_cells_after: int
    duplicate_rows_before: int
    duplicate_rows_after: int
    operation_reports: tuple[OperationReport, ...]


class CleaningExecutionError(CleaningError):
    """Raised when an operation fails mid-pipeline, carrying audit reports."""

    def __init__(self, message: str, reports: list[OperationReport], code: str = "cleaning_failed") -> None:
        super().__init__(message, code)
        self.reports = reports


class CleaningPipeline:
    """Runs an ordered list of `OperationSpec` steps on an isolated DataFrame copy."""

    def preview(self, df: pd.DataFrame, operations: list[OperationSpec]) -> CleaningPreviewResult:
        """Simulate the pipeline without persisting any version."""
        result = self._run(df, operations, enforce_outlier_approval=False)
        sample_df = result.cleaned_df.head(25)
        preview_rows = _dataframe_to_records(sample_df)
        requires_outlier = any(
            op.operation_type == "handle_outliers" and op.config.get("action") == "remove"
            for op in operations
        )
        return CleaningPreviewResult(
            rows_in=result.rows_in,
            rows_out=result.rows_out,
            rows_removed=result.rows_removed,
            rows_modified=result.rows_modified,
            columns_in=result.columns_in,
            columns_out=result.columns_out,
            columns_removed=result.columns_removed,
            missing_cells_before=result.missing_cells_before,
            missing_cells_after=result.missing_cells_after,
            duplicate_rows_before=result.duplicate_rows_before,
            duplicate_rows_after=result.duplicate_rows_after,
            has_risky_operations=any(is_risky_operation(op) for op in operations),
            requires_outlier_approval=requires_outlier,
            operation_reports=result.operation_reports,
            preview_rows=preview_rows,
            preview_columns=tuple(str(c) for c in sample_df.columns),
        )

    def execute(self, df: pd.DataFrame, operations: list[OperationSpec]) -> CleaningExecutionResult:
        """Execute all operations with strict outlier-removal approval checks."""
        return self._run(df, operations, enforce_outlier_approval=True)

    def _run(
        self,
        df: pd.DataFrame,
        operations: list[OperationSpec],
        *,
        enforce_outlier_approval: bool,
    ) -> CleaningExecutionResult:
        validate_operations(operations)

        # Keep an isolated copy with deterministic RangeIndex for row-modification accounting
        original = df.reset_index(drop=True)
        work = original.copy()
        rows_in = int(len(original))
        cols_in = int(len(original.columns))
        missing_before = int(original.isna().sum().sum()) if rows_in > 0 and cols_in > 0 else 0
        dup_before = _safe_dup_count(original)

        reports: list[OperationReport] = []
        for seq, op in enumerate(operations, start=1):
            step_rows_in = int(len(work))
            try:
                outcome = apply_operation(work, op, enforce_outlier_approval=enforce_outlier_approval)
                work = outcome.dataframe
                reports.append(
                    OperationReport(
                        sequence=seq,
                        operation_type=op.operation_type,
                        config=dict(op.config),
                        status=RunStatus.SUCCEEDED,
                        rows_in=step_rows_in,
                        rows_out=int(len(work)),
                        rows_affected=outcome.rows_affected,
                        summary=outcome.summary,
                        warnings=outcome.warnings,
                        invalid_samples=outcome.invalid_samples,
                    )
                )
            except CleaningError as exc:
                reports.append(
                    OperationReport(
                        sequence=seq,
                        operation_type=op.operation_type,
                        config=dict(op.config),
                        status=RunStatus.FAILED,
                        rows_in=step_rows_in,
                        rows_out=step_rows_in,
                        rows_affected=0,
                        summary=f"Failed: {exc}",
                        error_message=str(exc),
                    )
                )
                raise CleaningExecutionError(str(exc), reports, code=exc.code) from exc

        rows_out = int(len(work))
        cols_out = int(len(work.columns))
        rows_removed = max(0, rows_in - rows_out)
        rows_modified = _count_modified_rows(original, work)
        columns_removed = [str(c) for c in original.columns if c not in work.columns]
        missing_after = int(work.isna().sum().sum()) if rows_out > 0 and cols_out > 0 else 0
        dup_after = _safe_dup_count(work)

        return CleaningExecutionResult(
            cleaned_df=work.reset_index(drop=True),
            rows_in=rows_in,
            rows_out=rows_out,
            rows_removed=rows_removed,
            rows_modified=rows_modified,
            columns_in=cols_in,
            columns_out=cols_out,
            columns_removed=columns_removed,
            missing_cells_before=missing_before,
            missing_cells_after=missing_after,
            duplicate_rows_before=dup_before,
            duplicate_rows_after=dup_after,
            operation_reports=tuple(reports),
        )


def _count_modified_rows(original: pd.DataFrame, cleaned: pd.DataFrame) -> int:
    if len(cleaned) == 0 or len(cleaned.columns) == 0:
        return 0
    common_cols = [c for c in cleaned.columns if c in original.columns]
    if not common_cols:
        return 0
    surviving_idx = cleaned.index
    orig_slice = original.loc[surviving_idx, common_cols]
    clean_slice = cleaned[common_cols]

    modified_mask = pd.Series(False, index=surviving_idx)
    for col in common_cols:
        a = orig_slice[col].astype(object).where(orig_slice[col].notna(), "__IDQ_NULL__").astype(str)
        b = clean_slice[col].astype(object).where(clean_slice[col].notna(), "__IDQ_NULL__").astype(str)
        modified_mask = modified_mask | (a != b)
    return int(modified_mask.sum())


def _safe_dup_count(df: pd.DataFrame) -> int:
    if len(df) == 0 or len(df.columns) == 0:
        return 0
    try:
        return int(df.duplicated().sum())
    except TypeError:
        normalized = df.apply(lambda col: col.map(lambda v: str(v) if isinstance(v, (dict, list, set)) else v))
        return int(normalized.duplicated().sum())


def _dataframe_to_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for rec in df.to_dict(orient="records"):
        clean_rec: dict[str, Any] = {}
        for k, v in rec.items():
            if pd.isna(v):
                clean_rec[str(k)] = None
            elif hasattr(v, "isoformat"):
                clean_rec[str(k)] = v.isoformat()
            elif hasattr(v, "item"):
                clean_rec[str(k)] = v.item()
            else:
                clean_rec[str(k)] = v
        rows.append(clean_rec)
    return rows
