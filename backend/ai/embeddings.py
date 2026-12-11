"""Embedding abstraction and OpenAI text-embedding-3-small client with strict validation."""

from __future__ import annotations

import logging
import math
import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any

from backend.core.config import Settings, get_settings
from backend.database.models import EMBEDDING_DIMENSIONS
from backend.services.errors import AiError

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "text-embedding-3-small"
REQUIRED_EMBEDDING_DIMENSIONS = EMBEDDING_DIMENSIONS  # 1536
_SECRET_TOKEN_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")


def validate_embedding_vector(
    vector: Sequence[float],
    *,
    expected_dimensions: int = REQUIRED_EMBEDDING_DIMENSIONS,
) -> list[float]:
    """Ensure embedding vector has exact pgvector column length and finite numeric values."""
    if len(vector) != expected_dimensions:
        raise AiError(
            f"Embedding vector dimension mismatch: expected {expected_dimensions}, got {len(vector)}.",
            "invalid_embedding_dimensions",
        )
    validated: list[float] = []
    for val in vector:
        try:
            fval = float(val)
        except (TypeError, ValueError) as exc:
            raise AiError("Embedding vector contains non-numeric values.", "invalid_embedding_vector") from exc
        if not math.isfinite(fval):
            raise AiError("Embedding vector contains non-finite values.", "invalid_embedding_vector")
        validated.append(fval)
    return validated


def sanitize_api_error_message(raw_message: str, api_key: str = "") -> str:
    """Strip any API key or OpenAI bearer token fragments before surfacing or logging errors."""
    cleaned = raw_message or "Upstream OpenAI API error."
    if api_key and len(api_key) >= 4:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    cleaned = _SECRET_TOKEN_RE.sub("[REDACTED]", cleaned)
    return cleaned[:400]


class EmbeddingProvider(ABC):
    """Interface for text embedding providers producing 1536-dim pgvector vectors."""

    model_name: str
    dimensions: int

    @abstractmethod
    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Return validated embedding vectors in the same order as `texts`."""

    def embed_query(self, text: str) -> list[float]:
        """Embed a single non-empty search query."""
        vectors = self.embed_texts([text])
        return vectors[0]


class OpenAIEmbeddingClient(EmbeddingProvider):
    """OpenAI embedding provider pinned to `text-embedding-3-small` (1536 dimensions)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        dimensions: int = REQUIRED_EMBEDDING_DIMENSIONS,
        batch_size: int = 64,
        timeout_seconds: float | None = None,
        settings: Settings | None = None,
        client: Any | None = None,
    ) -> None:
        cfg = settings or get_settings()
        resolved_model = (model if model is not None else cfg.openai_embedding_model).strip() or EMBEDDING_MODEL
        if resolved_model != EMBEDDING_MODEL:
            raise AiError(
                f"Unsupported embedding model '{resolved_model}'. Expected '{EMBEDDING_MODEL}' for vector(1536).",
                "invalid_embedding_model",
            )
        if dimensions != REQUIRED_EMBEDDING_DIMENSIONS:
            raise AiError(
                f"Embedding dimensions must equal {REQUIRED_EMBEDDING_DIMENSIONS}.",
                "invalid_embedding_dimensions",
            )
        if batch_size < 1 or batch_size > 2048:
            raise AiError("batch_size must be between 1 and 2048.", "invalid_embedding_config")

        self._api_key = (api_key if api_key is not None else cfg.openai_api_key).strip()
        self.model_name = resolved_model
        self.dimensions = dimensions
        self.batch_size = batch_size
        self.timeout_seconds = float(
            timeout_seconds if timeout_seconds is not None else cfg.openai_request_timeout_seconds
        )
        self._injected_client = client
        self._client: Any | None = client

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []

        cleaned_inputs: list[str] = []
        for idx, item in enumerate(texts):
            if not isinstance(item, str) or not item.strip():
                raise AiError(f"Embedding input at index {idx} must be non-empty text.", "invalid_embedding_input")
            cleaned_inputs.append(item.strip())

        if not self._api_key and self._injected_client is None:
            raise AiError(
                "OPENAI_API_KEY is not configured; embeddings cannot be generated.",
                "missing_api_key",
            )

        client = self._get_client()
        results: list[list[float]] = []

        for offset in range(0, len(cleaned_inputs), self.batch_size):
            batch = cleaned_inputs[offset : offset + self.batch_size]
            try:
                response = client.embeddings.create(
                    model=self.model_name,
                    input=batch,
                )
            except AiError:
                raise
            except Exception as exc:
                safe_msg = sanitize_api_error_message(str(exc), self._api_key)
                logger.warning("openai_embedding_failed error_type=%s", type(exc).__name__)
                raise AiError(f"Embedding API request failed: {safe_msg}", "embedding_api_error") from exc

            data_items = list(getattr(response, "data", None) or [])
            if len(data_items) != len(batch):
                raise AiError(
                    f"Embedding response count mismatch: expected {len(batch)}, got {len(data_items)}.",
                    "embedding_api_error",
                )

            ordered = sorted(data_items, key=lambda item: int(getattr(item, "index", 0)))
            for item in ordered:
                vec = validate_embedding_vector(
                    getattr(item, "embedding", ()),
                    expected_dimensions=self.dimensions,
                )
                results.append(vec)

        return results

    def _get_client(self) -> Any:
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI(api_key=self._api_key, timeout=self.timeout_seconds)
        return self._client
