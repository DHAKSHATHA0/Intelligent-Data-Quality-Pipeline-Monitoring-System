"""Serialize cleaned DataFrames into the dataset's storage format."""

from __future__ import annotations

import json
from io import BytesIO
from typing import Any

import pandas as pd

from backend.database.models import DatasetFormat


def serialize_dataframe(
    df: pd.DataFrame,
    fmt: DatasetFormat,
    *,
    sheet_name: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Serialize `df` to CSV, XLSX, or JSON bytes plus reader config metadata."""
    if fmt == DatasetFormat.CSV:
        return df.to_csv(index=False).encode("utf-8"), {"encoding": "utf-8"}

    if fmt == DatasetFormat.XLSX:
        selected = sheet_name or "Cleaned"
        buf = BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name=selected)
        return buf.getvalue(), {"selected_sheet": selected, "available_sheets": [selected]}

    if fmt == DatasetFormat.JSON:
        records = []
        for row in df.to_dict(orient="records"):
            clean_row: dict[str, Any] = {}
            for k, v in row.items():
                if pd.isna(v):
                    clean_row[str(k)] = None
                elif hasattr(v, "isoformat"):
                    clean_row[str(k)] = v.isoformat()
                elif hasattr(v, "item"):
                    clean_row[str(k)] = v.item()
                else:
                    clean_row[str(k)] = v
            records.append(clean_row)
        payload = json.dumps(records, indent=2).encode("utf-8")
        return payload, {"encoding": "utf-8"}

    raise ValueError(f"Unsupported format: {fmt}")
