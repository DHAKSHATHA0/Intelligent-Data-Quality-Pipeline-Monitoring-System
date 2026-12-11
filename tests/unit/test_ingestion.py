"""Unit tests for dataset ingestion: validation, storage safety, and tabular readers."""

from __future__ import annotations

import uuid
from io import BytesIO

import openpyxl
import pytest

from backend.core.config import Settings
from backend.database.models import DatasetFormat
from backend.ingestion.readers import list_excel_sheets, read_tabular_bytes
from backend.ingestion.storage import (
    LocalDatasetStorage,
    S3DatasetStorage,
    generate_storage_key,
    get_storage,
    validate_storage_key,
)
from backend.ingestion.validators import (
    sanitize_filename,
    validate_extension,
    validate_file_size,
    validate_mime_and_signature,
)
from backend.services.errors import IngestionError, StorageError


def _make_xlsx(sheets: dict[str, list[list[object]]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for title, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=title)
        ws.title = title
        first = False
        for row in rows:
            ws.append(row)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_sanitize_filename_strips_paths_and_unsafe_chars() -> None:
    display, safe = sanitize_filename(r"C:\fakepath\..\..\evil orders (2026)!.csv")
    assert display == "evil orders (2026)!.csv"
    assert safe == "evil_orders_2026.csv"

    display2, safe2 = sanitize_filename("../../etc/passwd.json")
    assert display2 == "passwd.json"
    assert safe2 == "passwd.json"

    for bad in ("", "   ", ".", "..", "bad\x00name.csv", "bad\nname.csv"):
        with pytest.raises(IngestionError):
            sanitize_filename(bad)


def test_validate_extension_and_size() -> None:
    assert validate_extension("data.CSV") == DatasetFormat.CSV
    assert validate_extension("report.xlsx") == DatasetFormat.XLSX
    assert validate_extension("events.Json") == DatasetFormat.JSON

    for bad_name in ("notes.txt", "archive.zip", "legacy.xls", "data.csv.exe"):
        with pytest.raises(IngestionError) as exc:
            validate_extension(bad_name)
        assert exc.value.code == "unsupported_format"

    with pytest.raises(IngestionError) as empty_exc:
        validate_file_size(b"", 1024)
    assert empty_exc.value.code == "empty_file"

    with pytest.raises(IngestionError) as large_exc:
        validate_file_size(b"a" * 20, 10)
    assert large_exc.value.code == "file_too_large"


def test_validate_mime_and_signature() -> None:
    validate_mime_and_signature(DatasetFormat.CSV, b"a,b\n1,2\n", "text/csv; charset=utf-8")
    validate_mime_and_signature(DatasetFormat.CSV, b"a,b\n1,2\n", "application/vnd.ms-excel")

    with pytest.raises(IngestionError) as bad_mime:
        validate_mime_and_signature(DatasetFormat.CSV, b"a,b\n1,2\n", "application/pdf")
    assert bad_mime.value.code == "invalid_mime_type"

    with pytest.raises(IngestionError) as binary_csv:
        validate_mime_and_signature(DatasetFormat.CSV, b"PK\x03\x04fakezip", "text/csv")
    assert binary_csv.value.code == "invalid_file_content"

    with pytest.raises(IngestionError) as bad_xlsx:
        validate_mime_and_signature(DatasetFormat.XLSX, b"not-a-zip", None)
    assert bad_xlsx.value.code == "invalid_file_content"


def test_storage_key_validation_and_local_storage_no_overwrite(tmp_path) -> None:
    for unsafe in ("", "../secret.csv", "raw/../../x.csv", "/abs/path.csv", r"raw\back.csv", "C:drive.csv"):
        with pytest.raises(StorageError):
            validate_storage_key(unsafe)

    ds_id = uuid.uuid4()
    key1 = generate_storage_key(ds_id, 1, "sales.csv")
    key2 = generate_storage_key(ds_id, 1, "sales.csv")
    assert key1 != key2
    assert key1.startswith(f"raw/{ds_id}/v1_")

    storage = LocalDatasetStorage(tmp_path)
    storage.put_bytes(key1, b"id,val\n1,10\n")
    assert storage.exists(key1)
    assert storage.get_bytes(key1) == b"id,val\n1,10\n"
    with storage.open_read(key1) as handle:
        assert handle.read() == b"id,val\n1,10\n"

    with pytest.raises(StorageError) as dup:
        storage.put_bytes(key1, b"overwrite")
    assert dup.value.code == "duplicate_key"

    storage.delete(key1)
    assert not storage.exists(key1)

    s3_settings = Settings(storage_backend="s3", aws_s3_bucket="my-bucket")
    assert isinstance(get_storage(s3_settings), S3DatasetStorage)

    missing_bucket_settings = Settings(storage_backend="s3", aws_s3_bucket="", s3_bucket_name="")
    with pytest.raises(StorageError) as s3_exc:
        get_storage(missing_bucket_settings)
    assert s3_exc.value.code == "unsupported_storage"


def test_read_csv_encodings_and_empty_rejection() -> None:
    cp1252_bytes = "city,sales\nCafé,12.5\nMünchen,30.0\n".encode("cp1252")
    parsed = read_tabular_bytes(DatasetFormat.CSV, cp1252_bytes)
    assert parsed.row_count == 2
    assert parsed.column_count == 2
    assert parsed.columns == [(0, "city", "string"), (1, "sales", "float")]
    assert len(parsed.schema_fingerprint) == 64

    with pytest.raises(IngestionError):
        read_tabular_bytes(DatasetFormat.CSV, b"   \n  ")

    with pytest.raises(IngestionError):
        read_tabular_bytes(DatasetFormat.CSV, b"col1,col2\n")


def test_read_multisheet_xlsx_and_json_variants() -> None:
    xlsx_bytes = _make_xlsx(
        {
            "Raw": [["id", "active"], [1, True], [2, False]],
            "Summary": [["region", "revenue", "dt"], ["North", 100, "2026-01-01"], ["South", 250, "2026-01-02"]],
        }
    )
    assert list_excel_sheets(xlsx_bytes) == ["Raw", "Summary"]

    parsed_summary = read_tabular_bytes(DatasetFormat.XLSX, xlsx_bytes, sheet_name="Summary")
    assert parsed_summary.row_count == 2
    assert parsed_summary.columns == [(0, "region", "string"), (1, "revenue", "integer"), (2, "dt", "datetime")]
    assert parsed_summary.read_config["selected_sheet"] == "Summary"
    assert parsed_summary.read_config["available_sheets"] == ["Raw", "Summary"]

    with pytest.raises(IngestionError) as missing_sheet:
        read_tabular_bytes(DatasetFormat.XLSX, xlsx_bytes, sheet_name="DoesNotExist")
    assert missing_sheet.value.code == "invalid_sheet"

    json_records = b'[{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]'
    parsed_json = read_tabular_bytes(DatasetFormat.JSON, json_records)
    assert parsed_json.row_count == 2
    assert parsed_json.columns == [(0, "id", "integer"), (1, "name", "string")]

    json_cols = b'{"order_id": [10, 11], "amount": [19.5, 42.0]}'
    parsed_cols = read_tabular_bytes(DatasetFormat.JSON, json_cols)
    assert parsed_cols.row_count == 2
    assert parsed_cols.columns == [(0, "order_id", "integer"), (1, "amount", "float")]

    for bad_json in (b"[]", b"{}", b"123", b"[1, 2, 3]", b'{"a": [1], "b": [1, 2]}', b"{not json"):
        with pytest.raises(IngestionError):
            read_tabular_bytes(DatasetFormat.JSON, bad_json)
