"""Deterministic text normalization, tiktoken token counting, and overlapping chunking."""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from dataclasses import dataclass

from backend.services.errors import AiError

logger = logging.getLogger(__name__)

DEFAULT_ENCODING = "cl100k_base"
DEFAULT_CHUNK_SIZE_TOKENS = 400
DEFAULT_CHUNK_OVERLAP_TOKENS = 50
MAX_DOCUMENT_CHARS = 2_000_000


@dataclass(frozen=True)
class TextChunk:
    chunk_index: int
    content: str
    token_count: int


def normalize_text(text: str) -> str:
    """Normalize line endings, Unicode NFC composition, null bytes, and excessive blank lines."""
    if not isinstance(text, str):
        raise AiError("Document text must be a string.", "invalid_document_text")
    cleaned = text.replace("\x00", "")
    cleaned = unicodedata.normalize("NFC", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in cleaned.split("\n")]
    normalized = "\n".join(lines)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


_FAILED_ENCODINGS: set[str] = set()
_ENCODING_CACHE: dict[str, object] = {}


def _load_tiktoken_encoding(encoding_name: str = DEFAULT_ENCODING):
    if encoding_name in _ENCODING_CACHE:
        return _ENCODING_CACHE[encoding_name]
    if encoding_name in _FAILED_ENCODINGS:
        raise RuntimeError(f"tiktoken encoding '{encoding_name}' previously failed to load.")

    import requests
    import tiktoken
    from tiktoken import load as tiktoken_load

    orig_read_file = tiktoken_load.read_file

    def _bounded_read_file(blobpath: str) -> bytes:
        if blobpath.startswith(("http://", "https://")):
            resp = requests.get(blobpath, timeout=(2.0, 5.0))
            resp.raise_for_status()
            return resp.content
        return orig_read_file(blobpath)

    tiktoken_load.read_file = _bounded_read_file
    try:
        enc = tiktoken.get_encoding(encoding_name)
    except Exception:
        _FAILED_ENCODINGS.add(encoding_name)
        raise
    finally:
        tiktoken_load.read_file = orig_read_file
    _ENCODING_CACHE[encoding_name] = enc
    return enc


def estimate_tokens_fallback(text: str) -> int:
    """Safe offline token estimate when tiktoken encodings cannot be loaded."""
    stripped = text.strip()
    if not stripped:
        return 0
    # ~4 characters per token heuristic bounded at least by whitespace word count
    word_count = len(stripped.split())
    char_est = math.ceil(len(stripped) / 4)
    return max(word_count, char_est, 1)


def count_tokens(
    text: str,
    *,
    encoding_name: str = DEFAULT_ENCODING,
    use_fallback_on_error: bool = True,
) -> int:
    """Count BPE tokens with tiktoken, falling back safely if encoding data is unavailable."""
    normalized = normalize_text(text)
    if not normalized:
        return 0
    try:
        enc = _load_tiktoken_encoding(encoding_name)
        return len(enc.encode_ordinary(normalized))
    except Exception as exc:
        if not use_fallback_on_error:
            raise
        logger.warning("tiktoken_unavailable_using_fallback error_type=%s", type(exc).__name__)
        return estimate_tokens_fallback(normalized)


def chunk_text(
    text: str,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE_TOKENS,
    overlap: int = DEFAULT_CHUNK_OVERLAP_TOKENS,
    encoding_name: str = DEFAULT_ENCODING,
    max_input_chars: int = MAX_DOCUMENT_CHARS,
) -> list[TextChunk]:
    """Split text deterministically into overlapping token chunks ordered by `chunk_index`."""
    if chunk_size < 1:
        raise AiError("chunk_size must be at least 1 token.", "invalid_chunk_config")
    if overlap < 0 or overlap >= chunk_size:
        raise AiError("overlap must be >= 0 and strictly less than chunk_size.", "invalid_chunk_config")
    if max_input_chars < 1:
        raise AiError("max_input_chars must be positive.", "invalid_chunk_config")
    if not isinstance(text, str):
        raise AiError("Document text must be a string.", "invalid_document_text")
    if len(text) > max_input_chars:
        raise AiError(
            f"Document exceeds maximum allowed length ({max_input_chars} characters).",
            "document_too_large",
        )

    normalized = normalize_text(text)
    if not normalized:
        return []

    try:
        enc = _load_tiktoken_encoding(encoding_name)
        tokens = enc.encode_ordinary(normalized)
        return _chunk_by_tiktoken(tokens, enc, chunk_size=chunk_size, overlap=overlap)
    except Exception as exc:
        logger.warning("tiktoken_chunk_fallback error_type=%s", type(exc).__name__)
        return _chunk_by_fallback(normalized, chunk_size=chunk_size, overlap=overlap)


def _chunk_by_tiktoken(
    tokens: list[int],
    enc,
    *,
    chunk_size: int,
    overlap: int,
) -> list[TextChunk]:
    if not tokens:
        return []

    step = chunk_size - overlap
    chunks: list[TextChunk] = []
    start = 0
    while start < len(tokens):
        end = min(start + chunk_size, len(tokens))
        window = tokens[start:end]
        raw_piece = enc.decode(window)
        piece = raw_piece.strip()
        if piece:
            piece_tokens = len(enc.encode_ordinary(piece))
            chunks.append(
                TextChunk(
                    chunk_index=len(chunks),
                    content=piece,
                    token_count=piece_tokens,
                )
            )
        if end >= len(tokens):
            break
        start += step
    return chunks


def _chunk_by_fallback(
    normalized: str,
    *,
    chunk_size: int,
    overlap: int,
) -> list[TextChunk]:
    words = normalized.split()
    if not words:
        return []

    # If text is one long unbroken token (e.g. CJK or unspaced data), slice characters at ~4 chars/token
    max_chars_per_window = chunk_size * 4
    overlap_chars = overlap * 4
    if len(words) == 1 and len(words[0]) > max_chars_per_window:
        token_str = words[0]
        step_chars = max(1, max_chars_per_window - overlap_chars)
        chunks: list[TextChunk] = []
        pos = 0
        while pos < len(token_str):
            end = min(pos + max_chars_per_window, len(token_str))
            piece = token_str[pos:end]
            chunks.append(
                TextChunk(
                    chunk_index=len(chunks),
                    content=piece,
                    token_count=estimate_tokens_fallback(piece),
                )
            )
            if end >= len(token_str):
                break
            pos += step_chars
        return chunks

    step = max(1, chunk_size - overlap)
    chunks = []
    start = 0
    while start < len(words):
        end = min(start + chunk_size, len(words))
        piece = " ".join(words[start:end]).strip()
        if piece:
            chunks.append(
                TextChunk(
                    chunk_index=len(chunks),
                    content=piece,
                    token_count=estimate_tokens_fallback(piece),
                )
            )
        if end >= len(words):
            break
        start += step
    return chunks
