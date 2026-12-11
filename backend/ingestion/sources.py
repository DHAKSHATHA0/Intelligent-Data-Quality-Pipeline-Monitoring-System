"""Extensible source interface for dataset ingestion (files now, APIs/DBs later)."""

from __future__ import annotations

from abc import ABC, abstractmethod

from backend.ingestion.readers import ParsedDataset, read_tabular_bytes
from backend.ingestion.validators import (
    sanitize_filename,
    validate_extension,
    validate_file_size,
    validate_mime_and_signature,
)


class DataSource(ABC):
    """Contract implemented by all dataset ingestion sources."""

    source_type: str

    @abstractmethod
    def load(self) -> ParsedDataset:
        """Validate and parse the source payload into a `ParsedDataset`."""


class UploadedFileSource(DataSource):
    """Ingestion source backed by an uploaded file payload."""

    source_type = "uploaded_file"

    def __init__(
        self,
        *,
        raw_filename: str,
        data: bytes,
        max_bytes: int,
        content_type: str | None = None,
        sheet_name: str | None = None,
        encoding: str | None = None,
    ) -> None:
        self.display_filename, self.safe_filename = sanitize_filename(raw_filename)
        self.file_format = validate_extension(self.display_filename)
        self.file_size_bytes = validate_file_size(data, max_bytes)
        validate_mime_and_signature(self.file_format, data, content_type=content_type)
        self.data = data
        self.sheet_name = sheet_name
        self.encoding = encoding

    def load(self) -> ParsedDataset:
        return read_tabular_bytes(
            self.file_format,
            self.data,
            sheet_name=self.sheet_name,
            encoding=self.encoding,
        )
