"""Phase 10 GenAI package: chunking, embeddings, retrieval, live evidence, and RAG orchestration."""

from backend.ai.chunking import TextChunk, chunk_text, count_tokens, normalize_text
from backend.ai.embeddings import (
    EMBEDDING_MODEL,
    REQUIRED_EMBEDDING_DIMENSIONS,
    EmbeddingProvider,
    OpenAIEmbeddingClient,
    validate_embedding_vector,
)
from backend.ai.evidence import EvidenceBundle, EvidenceItem, collect_evidence
from backend.ai.orchestrator import (
    AiResponse,
    ChatCompletionProvider,
    ChatTurnResult,
    Citation,
    OpenAIChatClient,
    orchestrate_question,
)
from backend.ai.retriever import RetrievedChunk, retrieve_relevant_chunks

__all__ = [
    "AiResponse",
    "ChatCompletionProvider",
    "ChatTurnResult",
    "Citation",
    "EMBEDDING_MODEL",
    "EmbeddingProvider",
    "EvidenceBundle",
    "EvidenceItem",
    "OpenAIChatClient",
    "OpenAIEmbeddingClient",
    "REQUIRED_EMBEDDING_DIMENSIONS",
    "RetrievedChunk",
    "TextChunk",
    "chunk_text",
    "collect_evidence",
    "count_tokens",
    "normalize_text",
    "orchestrate_question",
    "retrieve_relevant_chunks",
    "validate_embedding_vector",
]
