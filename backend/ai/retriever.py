"""Authorized pgvector cosine-similarity and keyword retrieval over `document_chunks`."""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.ai.embeddings import (
    REQUIRED_EMBEDDING_DIMENSIONS,
    EmbeddingProvider,
    validate_embedding_vector,
)
from backend.database.models import Document, DocumentChunk, DocumentSource, User, UserRole
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset
from backend.services.errors import AiError

logger = logging.getLogger(__name__)

# Unscoped (dataset_id IS NULL) documents authored by an ADMIN with one of these types
# are treated as platform-wide authorized system knowledge documents.
SYSTEM_DOCUMENT_SOURCES: frozenset[DocumentSource] = frozenset(
    {
        DocumentSource.DATA_DICTIONARY,
        DocumentSource.VALIDATION_RULE,
        DocumentSource.PIPELINE,
        DocumentSource.TROUBLESHOOTING,
        DocumentSource.BUSINESS_DEFINITION,
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    source_type: DocumentSource
    dataset_id: uuid.UUID | None
    chunk_index: int
    content: str
    token_count: int | None
    similarity_score: float
    retrieval_method: str


def user_can_read_document(
    session: Session,
    actor: AuthenticatedUser,
    document: Document,
    owner_role: UserRole | None = None,
) -> bool:
    """Enforce dataset-level authorization and unscoped private document isolation."""
    if not actor.is_active:
        return False

    if document.dataset_id is not None:
        return user_can_read_dataset(session, actor, document.dataset_id)

    if actor.role == UserRole.ADMIN or document.owner_id == actor.id:
        return True

    resolved_owner_role = owner_role
    if resolved_owner_role is None:
        resolved_owner_role = session.scalar(select(User.role).where(User.id == document.owner_id))

    return resolved_owner_role == UserRole.ADMIN and document.source_type in SYSTEM_DOCUMENT_SOURCES


def retrieve_relevant_chunks(
    session: Session,
    actor: AuthenticatedUser,
    query: str,
    *,
    embedding_provider: EmbeddingProvider | None = None,
    dataset_id: uuid.UUID | None = None,
    include_system_docs: bool = True,
    top_k: int = 5,
    allow_keyword_fallback: bool = True,
) -> list[RetrievedChunk]:
    """Retrieve authorized chunks by pgvector cosine similarity, with keyword fallback."""
    if top_k < 1 or top_k > 50:
        raise AiError("top_k must be between 1 and 50.", "invalid_retrieval_config")
    cleaned_query = " ".join((query or "").split())
    if not cleaned_query:
        return []
    if not actor.is_active:
        return []

    if dataset_id is not None and not user_can_read_dataset(session, actor, dataset_id):
        return []

    authorized_docs = _authorized_documents(
        session,
        actor,
        dataset_id=dataset_id,
        include_system_docs=include_system_docs,
    )
    if not authorized_docs:
        return []
    doc_ids = list(authorized_docs.keys())

    if embedding_provider is not None:
        try:
            raw_vec = embedding_provider.embed_query(cleaned_query)
            query_vec = validate_embedding_vector(
                raw_vec,
                expected_dimensions=REQUIRED_EMBEDDING_DIMENSIONS,
            )
            vector_hits = _vector_search(
                session,
                query_vec=query_vec,
                authorized_docs=authorized_docs,
                doc_ids=doc_ids,
                top_k=top_k,
            )
            if vector_hits or not allow_keyword_fallback:
                return vector_hits
        except AiError as exc:
            if not allow_keyword_fallback or exc.code not in {"missing_api_key", "embedding_api_error"}:
                raise
            logger.info("vector_retrieval_fallback reason=%s", exc.code)

    if not allow_keyword_fallback:
        return []
    return _keyword_search(
        session,
        query=cleaned_query,
        authorized_docs=authorized_docs,
        doc_ids=doc_ids,
        top_k=top_k,
    )


def _authorized_documents(
    session: Session,
    actor: AuthenticatedUser,
    *,
    dataset_id: uuid.UUID | None,
    include_system_docs: bool,
) -> dict[uuid.UUID, Document]:
    stmt = select(Document, User.role).join(User, User.id == Document.owner_id)
    if dataset_id is not None:
        if include_system_docs:
            stmt = stmt.where((Document.dataset_id == dataset_id) | (Document.dataset_id.is_(None)))
        else:
            stmt = stmt.where(Document.dataset_id == dataset_id)
    elif not include_system_docs:
        stmt = stmt.where(Document.dataset_id.is_not(None))

    rows = session.execute(stmt).all()
    allowed: dict[uuid.UUID, Document] = {}
    for doc, owner_role in rows:
        if user_can_read_document(session, actor, doc, owner_role=owner_role):
            allowed[doc.id] = doc
    return allowed


def _vector_search(
    session: Session,
    *,
    query_vec: list[float],
    authorized_docs: dict[uuid.UUID, Document],
    doc_ids: list[uuid.UUID],
    top_k: int,
) -> list[RetrievedChunk]:
    distance_expr = DocumentChunk.embedding.cosine_distance(query_vec).label("distance")
    stmt = (
        select(DocumentChunk, distance_expr)
        .where(
            DocumentChunk.document_id.in_(doc_ids),
            DocumentChunk.embedding.is_not(None),
        )
        .order_by(distance_expr.asc(), DocumentChunk.chunk_index.asc())
        .limit(top_k)
    )
    rows = session.execute(stmt).all()
    results: list[RetrievedChunk] = []
    for chunk, distance in rows:
        doc = authorized_docs[chunk.document_id]
        sim = max(0.0, min(1.0, 1.0 - float(distance)))
        results.append(
            RetrievedChunk(
                chunk_id=chunk.id,
                document_id=doc.id,
                document_title=doc.title,
                source_type=doc.source_type,
                dataset_id=doc.dataset_id,
                chunk_index=chunk.chunk_index,
                content=chunk.content,
                token_count=chunk.token_count,
                similarity_score=round(sim, 6),
                retrieval_method="vector",
            )
        )
    return results


def _keyword_search(
    session: Session,
    *,
    query: str,
    authorized_docs: dict[uuid.UUID, Document],
    doc_ids: list[uuid.UUID],
    top_k: int,
) -> list[RetrievedChunk]:
    terms = set(_TOKEN_RE.findall(query.lower()))
    if not terms:
        return []

    chunks = session.scalars(
        select(DocumentChunk)
        .where(DocumentChunk.document_id.in_(doc_ids))
        .order_by(DocumentChunk.document_id.asc(), DocumentChunk.chunk_index.asc())
    ).all()

    scored: list[tuple[float, int, DocumentChunk]] = []
    for chunk in chunks:
        doc = authorized_docs[chunk.document_id]
        haystack = f"{doc.title} {chunk.content}".lower()
        hay_tokens = set(_TOKEN_RE.findall(haystack))
        matches = len(terms & hay_tokens)
        if matches == 0:
            # Also allow exact substring match for non-ASCII / punctuation terms
            if query.lower() not in haystack:
                continue
            matches = 1
        score = round(min(1.0, matches / max(len(terms), 1)), 6)
        scored.append((score, -chunk.chunk_index, chunk))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    results: list[RetrievedChunk] = []
    for score, _neg_idx, chunk in scored[:top_k]:
        doc = authorized_docs[chunk.document_id]
        results.append(
            RetrievedChunk(
                chunk_id=chunk.id,
                document_id=doc.id,
                document_title=doc.title,
                source_type=doc.source_type,
                dataset_id=doc.dataset_id,
                chunk_index=chunk.chunk_index,
                content=chunk.content,
                token_count=chunk.token_count,
                similarity_score=score,
                retrieval_method="keyword",
            )
        )
    return results
