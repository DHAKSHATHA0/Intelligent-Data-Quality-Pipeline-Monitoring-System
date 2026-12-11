"""Tabular file parsing, encoding detection, Excel sheet inspection, and schema extraction."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from io import BytesIO, StringIO
from typing import Any
from zipfile import BadZipFile

import openpyxl
import pandas as pd
from charset_normalizer import from_bytes
from openpyxl.utils.exceptions import InvalidFileException
from pandas.errors import EmptyDataError, ParserError

from backend.database.models import DatasetFormat
from backend.services.errors import IngestionError


@dataclass(frozen=True)
class ParsedDataset:
    """Validated tabular representation and structural metadata (no profiling stats)."""

    dataframe: pd.DataFrame
    row_count: int
    column_count: int
    columns: list[tuple[int, str, str]]
    schema_fingerprint: str
    read_config: dict[str, Any]


def decode_text_bytes(data: bytes, preferred_encoding: str | None = None) -> tuple[str, str]:
    """Decode CSV or JSON bytes into text, returning `(text, encoding_used)`."""
    candidates: list[str] = []
    if preferred_encoding:
        candidates.append(preferred_encoding)
    candidates.extend(["utf-8-sig", "utf-8"])

    best = from_bytes(data[:65536]).best()
    if best is not None and best.encoding:
        candidates.append(best.encoding)
    candidates.extend(["cp1252", "latin-1"])

    seen: set[str] = set()
    for encoding in candidates:
        key = encoding.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            text = data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        if not text.strip():
            raise IngestionError("The uploaded file is empty.", "empty_file")
        return text, encoding

    raise IngestionError("Could not decode the file with a supported text encoding.", "encoding_error")


def list_excel_sheets(data: bytes) -> list[str]:
    """Return worksheet names from a valid `.xlsx` payload."""
    if not data:
        raise IngestionError("The uploaded file is empty.", "empty_file")
    try:
        workbook = openpyxl.load_workbook(BytesIO(data), read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException, OSError, ValueError, KeyError) as exc:
        raise IngestionError("Could not open the Excel workbook. Verify it is a valid .xlsx file.", "invalid_file_content") from exc
    try:
        sheets = list(workbook.sheetnames)
    finally:
        workbook.close()
    if not sheets:
        raise IngestionError("The Excel workbook contains no worksheets.", "empty_file")
    return sheets


def load_dataframe_from_bytes(
    fmt: DatasetFormat,
    data: bytes,
    *,
    sheet_name: str | None = None,
    encoding: str | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse validated CSV, XLSX, or JSON bytes into a DataFrame without extra copies."""
    read_config: dict[str, Any] = {}
    if fmt == DatasetFormat.CSV:
        text, used_encoding = decode_text_bytes(data, preferred_encoding=encoding)
        read_config["encoding"] = used_encoding
        try:
            df = pd.read_csv(StringIO(text))
        except EmptyDataError as exc:
            raise IngestionError("The CSV file contains no data.", "empty_file") from exc
        except (ParserError, ValueError, UnicodeDecodeError) as exc:
            raise IngestionError(f"Could not parse CSV file: {exc}", "parse_error") from exc

    elif fmt == DatasetFormat.XLSX:
        sheets = list_excel_sheets(data)
        selected_sheet = sheet_name if sheet_name is not None else sheets[0]
        if selected_sheet not in sheets:
            raise IngestionError(
                f"Worksheet '{selected_sheet}' was not found. Available sheets: {', '.join(sheets)}.",
                "invalid_sheet",
            )
        read_config["selected_sheet"] = selected_sheet
        read_config["available_sheets"] = sheets
        try:
            df = pd.read_excel(BytesIO(data), sheet_name=selected_sheet, engine="openpyxl")
        except (BadZipFile, InvalidFileException, ValueError, OSError, KeyError) as exc:
            raise IngestionError(f"Could not read Excel worksheet '{selected_sheet}': {exc}", "parse_error") from exc

    elif fmt == DatasetFormat.JSON:
        text, used_encoding = decode_text_bytes(data, preferred_encoding=encoding)
        read_config["encoding"] = used_encoding
        df = _parse_json_to_dataframe(text)
    else:
        raise IngestionError(f"Unsupported format: {fmt.value}", "unsupported_format")

    if len(df.columns) > 0:
        df.columns = _normalize_column_names(list(df.columns))
    return df, read_config


def read_tabular_bytes(
    fmt: DatasetFormat,
    data: bytes,
    *,
    sheet_name: str | None = None,
    encoding: str | None = None,
) -> ParsedDataset:
    """Parse validated CSV, XLSX, or JSON bytes into a normalized `ParsedDataset`."""
    df, read_config = load_dataframe_from_bytes(
        fmt,
        data,
        sheet_name=sheet_name,
        encoding=encoding,
    )
    return _build_parsed_dataset(df, read_config)


def _parse_json_to_dataframe(text: str) -> pd.DataFrame:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise IngestionError(f"Invalid JSON syntax: {exc.msg}", "parse_error") from exc

    if isinstance(payload, list):
        if not payload:
            raise IngestionError("The JSON array is empty.", "empty_file")
        if not all(isinstance(item, dict) for item in payload):
            raise IngestionError(
                "JSON arrays must contain JSON objects (records).",
                "invalid_file_content",
            )
        normalized = [_flatten_json_values(record) for record in payload]
        return pd.DataFrame(normalized)

    if isinstance(payload, dict):
        if not payload:
            raise IngestionError("The JSON object is empty.", "empty_file")
        if all(isinstance(val, list) for val in payload.values()):
            lengths = {len(val) for val in payload.values()}
            if len(lengths) != 1:
                raise IngestionError(
                    "Column-oriented JSON object lists must all have the same length.",
                    "invalid_file_content",
                )
            only_len = next(iter(lengths))
            if only_len == 0:
                raise IngestionError("The JSON dataset contains no rows.", "empty_file")
            normalized_cols = {
                str(k): [_scalarize(item) for item in v] for k, v in payload.items()
            }
            return pd.DataFrame(normalized_cols)
        return pd.DataFrame([_flatten_json_values(payload)])

    raise IngestionError(
        "JSON datasets must be a non-empty array of objects or a JSON object.",
        "invalid_file_content",
    )


def _flatten_json_values(record: dict[str, Any]) -> dict[str, Any]:
    return {str(key): _scalarize(value) for key, value in record.items()}


def _scalarize(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return value


def _build_parsed_dataset(df: pd.DataFrame, read_config: dict[str, Any]) -> ParsedDataset:
    if len(df.columns) == 0:
        raise IngestionError("The uploaded dataset contains no columns.", "empty_file")
    if len(df) == 0:
        raise IngestionError("The uploaded dataset contains no data rows.", "empty_file")

    clean_names = [str(c) for c in df.columns]

    columns: list[tuple[int, str, str]] = []
    for idx, col_name in enumerate(clean_names):
        inferred = _infer_column_type(df.iloc[:, idx])
        columns.append((idx, col_name, inferred))

    fingerprint_payload = json.dumps(
        [[name, dtype] for _, name, dtype in columns],
        separators=(",", ":"),
    ).encode("utf-8")
    fingerprint = hashlib.sha256(fingerprint_payload).hexdigest()

    return ParsedDataset(
        dataframe=df,
        row_count=int(len(df)),
        column_count=int(len(clean_names)),
        columns=columns,
        schema_fingerprint=fingerprint,
        read_config=read_config,
    )


def _normalize_column_names(raw_columns: list[Any]) -> list[str]:
    seen: dict[str, int] = {}
    result: list[str] = []
    for idx, raw in enumerate(raw_columns):
        name = "" if raw is None else str(raw).strip()
        if not name or name.startswith("Unnamed:"):
            name = f"column_{idx + 1}"
        name = name[:255]
        count = seen.get(name, 0)
        if count > 0:
            suffix = f"_{count + 1}"
            candidate = f"{name[: 255 - len(suffix)]}{suffix}"
        else:
            candidate = name
        seen[name] = count + 1
        result.append(candidate)
    return result


def _infer_column_type(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_integer_dtype(series):
        return "integer"
    if pd.api.types.is_float_dtype(series):
        return "float"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "datetime"

    non_null = series.dropna()
    if non_null.empty:
        return "unknown"

    sample = non_null.head(200)
    if sample.map(lambda v: isinstance(v, bool)).all():
        return "boolean"

    as_str = sample.astype(str).str.strip()
    lowered = as_str.str.lower()
    if lowered.isin({"true", "false"}).all():
        return "boolean"

    numeric = pd.to_numeric(as_str, errors="coerce")
    if numeric.notna().all():
        if (numeric % 1 == 0).all():
            return "integer"
        return "float"

    parsed_dates = pd.to_datetime(as_str, errors="coerce", format="mixed")
    if parsed_dates.notna().all():
        return "datetime"

    return "string"
