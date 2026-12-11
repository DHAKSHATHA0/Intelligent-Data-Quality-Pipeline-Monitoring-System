"""Dataset ingestion: storage abstraction, validation, parsing, and source interfaces."""

from __future__ import annotations

from backend.ingestion.readers import ParsedDataset, list_excel_sheets, read_tabular_bytes
from backend.ingestion.sources import DataSource, UploadedFileSource
from backend.ingestion.storage import (
    DatasetStorage,
    LocalDatasetStorage,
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

__all__ = [
    "DataSource",
    "DatasetStorage",
    "LocalDatasetStorage",
    "ParsedDataset",
    "UploadedFileSource",
    "generate_storage_key",
    "get_storage",
    "list_excel_sheets",
    "read_tabular_bytes",
    "sanitize_filename",
    "validate_extension",
    "validate_file_size",
    "validate_mime_and_signature",
    "validate_storage_key",
]
