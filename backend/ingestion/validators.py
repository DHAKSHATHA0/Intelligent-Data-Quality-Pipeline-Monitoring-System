"""Input validation for uploaded files: filename safety, extension, size, MIME, and magic bytes."""

from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath

from backend.database.models import DatasetFormat
from backend.services.errors import IngestionError

ALLOWED_EXTENSIONS: dict[str, DatasetFormat] = {
    ".csv": DatasetFormat.CSV,
    ".xlsx": DatasetFormat.XLSX,
    ".json": DatasetFormat.JSON,
}

ALLOWED_MIME_TYPES: dict[DatasetFormat, frozenset[str]] = {
    DatasetFormat.CSV: frozenset(
        {
            "text/csv",
            "application/csv",
            "text/plain",
            "application/vnd.ms-excel",
            "application/octet-stream",
        }
    ),
    DatasetFormat.XLSX: frozenset(
        {
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/octet-stream",
        }
    ),
    DatasetFormat.JSON: frozenset(
        {
            "application/json",
            "text/json",
            "text/plain",
            "application/octet-stream",
        }
    ),
}

_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
_BINARY_PREFIXES: tuple[bytes, ...] = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"%PDF-",
    b"MZ",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF8",
    b"\x7fELF",
)


def sanitize_filename(raw_filename: str) -> tuple[str, str]:
    """Return `(display_filename, safe_storage_filename)` after stripping client paths."""
    if not raw_filename or "\x00" in raw_filename:
        raise IngestionError("Provide a valid filename.", "invalid_filename")

    # Strip both Windows and POSIX directory components regardless of server OS.
    stripped = PurePosixPath(PureWindowsPath(raw_filename.strip()).name).name
    if not stripped or stripped in {".", ".."}:
        raise IngestionError("Provide a valid filename.", "invalid_filename")
    if any(ord(ch) < 32 for ch in stripped):
        raise IngestionError("Filename contains unsupported control characters.", "invalid_filename")

    display_name = stripped[:255]
    path_obj = PurePosixPath(display_name)
    ext = path_obj.suffix.lower()
    stem = path_obj.stem or "dataset"
    safe_stem = _SAFE_STEM_RE.sub("_", stem).strip("._-") or "dataset"
    safe_stem = safe_stem[:100]
    safe_filename = f"{safe_stem}{ext}"
    return display_name, safe_filename


def validate_extension(filename: str) -> DatasetFormat:
    """Validate that the filename ends with `.csv`, `.xlsx`, or `.json`."""
    ext = PurePosixPath(filename).suffix.lower()
    fmt = ALLOWED_EXTENSIONS.get(ext)
    if fmt is None:
        raise IngestionError(
            "Unsupported file format. Upload a .csv, .xlsx, or .json file.",
            "unsupported_format",
        )
    return fmt


def validate_file_size(data: bytes, max_bytes: int) -> int:
    """Reject empty payloads and payloads exceeding the configured byte limit."""
    size = len(data)
    if size == 0:
        raise IngestionError("The uploaded file is empty.", "empty_file")
    if size > max_bytes:
        max_mb = max_bytes / (1024 * 1024)
        raise IngestionError(
            f"File size ({size} bytes) exceeds the {max_mb:.1f} MB upload limit.",
            "file_too_large",
        )
    return size


def validate_mime_and_signature(
    fmt: DatasetFormat,
    data: bytes,
    content_type: str | None = None,
) -> None:
    """Check optional MIME header and verify raw file signature matches the extension."""
    if content_type:
        normalized_mime = content_type.split(";", 1)[0].strip().lower()
        if normalized_mime and normalized_mime not in ALLOWED_MIME_TYPES[fmt]:
            raise IngestionError(
                f"MIME type '{normalized_mime}' is not valid for {fmt.value.upper()} files.",
                "invalid_mime_type",
            )

    if fmt == DatasetFormat.XLSX:
        if not data.startswith(b"PK\x03\x04"):
            raise IngestionError(
                "The file does not have a valid .xlsx archive signature.",
                "invalid_file_content",
            )
        return

    sample = data[:4096]
    if b"\x00" in sample:
        raise IngestionError(
            f"Binary null bytes are not allowed in {fmt.value.upper()} files.",
            "invalid_file_content",
        )
    for prefix in _BINARY_PREFIXES:
        if data.startswith(prefix):
            raise IngestionError(
                f"File contents appear to be binary rather than {fmt.value.upper()}.",
                "invalid_file_content",
            )
