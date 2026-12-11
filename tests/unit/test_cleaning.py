"""Unit tests for Phase 5 cleaning operations, pipelines, outlier approval, and edge cases."""

from __future__ import annotations

import pandas as pd
import pytest

from backend.cleaning.operations import OperationSpec
from backend.cleaning.pipeline import CleaningExecutionError, CleaningPipeline
from backend.database.models import RunStatus
from backend.services.errors import CleaningError


def test_missing_value_strategies() -> None:
    df = pd.DataFrame(
        {
            "a": [10.0, None, 30.0, 30.0],
            "b": ["x", "x", None, "y"],
            "mostly_empty": [None, None, None, "one"],
        }
    )
    pipe = CleaningPipeline()

    # Mean & mode & drop_columns
    res = pipe.execute(
        df,
        [
            OperationSpec("handle_missing", {"strategy": "drop_columns", "max_missing_pct": 75.0}),
            OperationSpec("handle_missing", {"strategy": "mean", "columns": ["a"]}),
            OperationSpec("handle_missing", {"strategy": "mode", "columns": ["b"]}),
        ],
    )
    assert "mostly_empty" not in res.cleaned_df.columns
    assert res.columns_removed == ["mostly_empty"]
    assert res.cleaned_df["a"].tolist() == [10.0, 23.333333333333332, 30.0, 30.0]
    assert res.cleaned_df["b"].tolist() == ["x", "x", "x", "y"]
    assert res.missing_cells_after == 0

    # Median, constant, ffill, bfill, drop_rows
    df2 = pd.DataFrame({"x": [None, 2.0, None, 10.0], "y": ["a", None, None, "d"]})
    res_fill = pipe.execute(
        df2,
        [
            OperationSpec("handle_missing", {"strategy": "median", "columns": ["x"]}),
            OperationSpec("handle_missing", {"strategy": "ffill", "columns": ["y"]}),
        ],
    )
    assert res_fill.cleaned_df["x"].tolist() == [6.0, 2.0, 6.0, 10.0]
    assert res_fill.cleaned_df["y"].tolist() == ["a", "a", "a", "d"]

    res_bfill_const = pipe.execute(
        df2,
        [
            OperationSpec("handle_missing", {"strategy": "bfill", "columns": ["y"]}),
            OperationSpec("handle_missing", {"strategy": "constant", "columns": ["x"], "fill_value": "0"}),
        ],
    )
    assert res_bfill_const.cleaned_df["y"].tolist() == ["a", "d", "d", "d"]
    assert res_bfill_const.cleaned_df["x"].iloc[0] == 0.0

    res_drop = pipe.execute(df2, [OperationSpec("handle_missing", {"strategy": "drop_rows", "columns": ["x"], "how": "any"})])
    assert res_drop.rows_removed == 2
    assert res_drop.rows_out == 2


def test_duplicate_removal_and_string_cleaning() -> None:
    df = pd.DataFrame(
        {
            "id": [1, 1, 2, 3],
            "city": ["  new   york ", "NEW YORK", "   ", "los-angeles"],
        }
    )
    pipe = CleaningPipeline()

    res_str = pipe.execute(
        df,
        [
            OperationSpec(
                "clean_strings",
                {
                    "columns": ["city"],
                    "strip_whitespace": True,
                    "standardize_categories": True,
                    "case_mode": "title",
                    "empty_to_null": True,
                    "replace_from": "-",
                    "replace_to": " ",
                },
            ),
            OperationSpec("remove_duplicates", {"columns": ["id"], "keep": "last"}),
        ],
    )
    assert res_str.rows_out == 3
    assert res_str.rows_removed == 1
    assert res_str.cleaned_df["city"].iloc[0] == "New York"
    assert pd.isna(res_str.cleaned_df["city"].iloc[1])
    assert res_str.cleaned_df["city"].iloc[2] == "Los Angeles"


def test_type_conversion_and_date_standardization_with_failure_reporting() -> None:
    df = pd.DataFrame(
        {
            "qty": ["10", "20", "bad"],
            "joined": ["2026/01/05", "Jan 6, 2026", "not-a-date"],
        }
    )
    pipe = CleaningPipeline()

    # Coerce reports warnings and invalid samples
    prev = pipe.preview(
        df,
        [
            OperationSpec("convert_types", {"columns": ["qty"], "target_type": "integer", "on_error": "coerce"}),
            OperationSpec("standardize_dates", {"columns": ["joined"], "output_format": "%Y-%m-%d", "on_error": "coerce"}),
        ],
    )
    assert len(prev.operation_reports[0].invalid_samples) == 1
    assert prev.operation_reports[0].warnings
    assert prev.preview_rows[0]["joined"] == "2026-01-05"
    assert prev.preview_rows[1]["joined"] == "2026-01-06"
    assert prev.preview_rows[2]["joined"] is None

    # Fail mode raises CleaningExecutionError with audit report
    with pytest.raises(CleaningExecutionError) as exc_info:
        pipe.execute(
            df,
            [OperationSpec("convert_types", {"columns": ["qty"], "target_type": "integer", "on_error": "fail"})],
        )
    assert exc_info.value.reports[0].status == RunStatus.FAILED


def test_outlier_capping_and_explicit_approval_for_removal() -> None:
    df = pd.DataFrame({"val": [10.0, 11.0, 12.0, 13.0, 14.0, 500.0]})
    pipe = CleaningPipeline()

    capped = pipe.execute(
        df,
        [OperationSpec("handle_outliers", {"columns": ["val"], "method": "iqr", "threshold": 1.5, "action": "cap"})],
    )
    assert capped.rows_out == 6
    assert capped.cleaned_df["val"].max() < 500.0

    # Removal without explicit flag raises
    with pytest.raises(CleaningExecutionError) as unapproved:
        pipe.execute(
            df,
            [OperationSpec("handle_outliers", {"columns": ["val"], "method": "zscore", "threshold": 1.5, "action": "remove"})],
        )
    assert unapproved.value.code == "outlier_removal_unapproved"

    # Removal with explicit flag succeeds
    removed = pipe.execute(
        df,
        [
            OperationSpec(
                "handle_outliers",
                {"columns": ["val"], "method": "zscore", "threshold": 1.5, "action": "remove", "allow_outlier_removal": True},
            )
        ],
    )
    assert removed.rows_out == 5
    assert removed.rows_removed == 1


def test_empty_dataset_and_invalid_pipeline_edge_cases() -> None:
    pipe = CleaningPipeline()
    empty_df = pd.DataFrame({"a": pd.Series(dtype="float64"), "b": pd.Series(dtype="object")})
    res = pipe.execute(
        empty_df,
        [
            OperationSpec("remove_duplicates", {"keep": "first"}),
            OperationSpec("clean_strings", {"columns": ["b"], "strip_whitespace": True}),
        ],
    )
    assert res.rows_in == 0
    assert res.rows_out == 0

    with pytest.raises(CleaningError):
        pipe.execute(empty_df, [])
