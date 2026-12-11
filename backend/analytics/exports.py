"""Power BI-compatible CSV and Excel exports built from real analytics outputs."""

from __future__ import annotations

from io import BytesIO
from typing import Any

import pandas as pd


def records_to_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    """Export tabular analytics or SQL query results to UTF-8 CSV."""
    df = pd.DataFrame(rows)
    return df.to_csv(index=False).encode("utf-8")


def analytics_to_excel_bytes(
    *,
    dataset_name: str,
    version_number: int,
    eda: dict[str, Any],
    kpi_result: dict[str, Any],
    sql_rows: list[dict[str, Any]] | None = None,
) -> bytes:
    """Build a multi-sheet Power BI-ready Excel workbook from real analytics outputs."""
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        summary_rows = [
            {
                "dataset_name": dataset_name,
                "version_number": version_number,
                "kpi_key": key,
                "label": val["label"],
                "value": val["value"],
                "formula": val["formula"],
            }
            for key, val in kpi_result.get("kpis", {}).items()
        ]
        pd.DataFrame(summary_rows or [{"dataset_name": dataset_name, "version_number": version_number}]).to_excel(
            writer, index=False, sheet_name="KPI_Summary"
        )

        num_summary = eda.get("numeric_summary", [])
        pd.DataFrame(num_summary or [{"note": "No numeric columns"}]).to_excel(
            writer, index=False, sheet_name="Numeric_EDA"
        )

        missing_summary = eda.get("missing_summary", [])
        pd.DataFrame(missing_summary or [{"note": "No columns"}]).to_excel(
            writer, index=False, sheet_name="Missing_Summary"
        )

        for key, rows in kpi_result.get("breakdowns", {}).items():
            safe_sheet = key.replace(":", "_")[:31]
            pd.DataFrame(rows or [{"note": "No rows"}]).to_excel(writer, index=False, sheet_name=safe_sheet)

        if sql_rows is not None:
            pd.DataFrame(sql_rows or [{"note": "No rows"}]).to_excel(
                writer, index=False, sheet_name="SQL_Query_Result"
            )

    return buf.getvalue()
