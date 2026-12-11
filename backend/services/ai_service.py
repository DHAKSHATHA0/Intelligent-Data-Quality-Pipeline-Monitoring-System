"""Application service for Phase 10 GenAI conversations, evidence-grounded Q&A, and RAG documents."""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.ai.chunking import chunk_text
from backend.ai.embeddings import (
    REQUIRED_EMBEDDING_DIMENSIONS,
    EmbeddingProvider,
    OpenAIEmbeddingClient,
    sanitize_api_error_message,
    validate_embedding_vector,
)
from backend.ai.orchestrator import AiResponse, ChatCompletionProvider, orchestrate_question
from backend.ai.retriever import SYSTEM_DOCUMENT_SOURCES, user_can_read_document
from backend.core.config import Settings, get_settings
from backend.database.models import (
    AiConversation,
    AiMessage,
    Document,
    DocumentChunk,
    DocumentSource,
    MessageRole,
    User,
    UserRole,
)
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_read_dataset, user_can_write_dataset
from backend.services.errors import AiError, PermissionDenied

logger = logging.getLogger(__name__)
_SECRET_TOKEN_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")


@dataclass(frozen=True)
class AiAvailabilityStatus:
    openai_configured: bool
    chat_model: str
    embedding_model: str
    message: str


@dataclass(frozen=True)
class AiConversationSummary:
    id: uuid.UUID
    title: str
    message_count: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class AiMessageInfo:
    id: uuid.UUID
    conversation_id: uuid.UUID
    role: MessageRole
    content: str
    evidence_json: dict[str, Any] | None
    created_at: datetime


@dataclass(frozen=True)
class AiConversationDetail:
    conversation: AiConversationSummary
    messages: tuple[AiMessageInfo, ...]


@dataclass(frozen=True)
class AskAssistantResult:
    conversation: AiConversationSummary
    user_message: AiMessageInfo
    assistant_message: AiMessageInfo
    response: AiResponse


@dataclass(frozen=True)
class DocumentChunkInfo:
    id: uuid.UUID
    chunk_index: int
    content: str
    token_count: int | None
    has_embedding: bool
    created_at: datetime


@dataclass(frozen=True)
class DocumentSummary:
    id: uuid.UUID
    title: str
    source_type: DocumentSource
    dataset_id: uuid.UUID | None
    owner_id: uuid.UUID
    chunk_count: int
    embedded_chunk_count: int
    embeddings_ready: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class DocumentDetail:
    summary: DocumentSummary
    body: str
    chunks: tuple[DocumentChunkInfo, ...]


def get_ai_availability(settings: Settings | None = None) -> AiAvailabilityStatus:
    """Return safe configuration status without ever exposing the raw OpenAI API key."""
    cfg = settings or get_settings()
    configured = bool(cfg.openai_api_key and cfg.openai_api_key.strip())
    if configured:
        msg = f"OpenAI configured (chat={cfg.openai_chat_model}, embeddings={cfg.openai_embedding_model})."
    else:
        msg = (
            "OPENAI_API_KEY is not configured. Running in offline evidence mode: "
            "live IDQ records and keyword document search remain available, while LLM synthesis is disabled."
        )
    return AiAvailabilityStatus(
        openai_configured=configured,
        chat_model=cfg.openai_chat_model,
        embedding_model=cfg.openai_embedding_model,
        message=msg,
    )


def create_conversation(
    session: Session,
    actor: AuthenticatedUser,
    *,
    title: str = "New Conversation",
) -> AiConversationSummary:
    """Create a private conversation owned by `actor`."""
    _require_active_actor(actor)
    cleaned_title = _clean_title(title, default="New Conversation")
    conv = AiConversation(user_id=actor.id, title=cleaned_title)
    session.add(conv)
    session.commit()
    session.refresh(conv)
    return AiConversationSummary(
        id=conv.id,
        title=conv.title,
        message_count=0,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


def list_conversations(
    session: Session,
    actor: AuthenticatedUser,
    *,
    limit: int = 50,
) -> list[AiConversationSummary]:
    """List only conversations owned by `actor`, newest first."""
    if not actor.is_active:
        return []
    clamped = max(1, min(limit, 200))
    rows = session.execute(
        select(AiConversation, func.count(AiMessage.id))
        .outerjoin(AiMessage, AiMessage.conversation_id == AiConversation.id)
        .where(AiConversation.user_id == actor.id)
        .group_by(AiConversation.id)
        .order_by(AiConversation.updated_at.desc(), AiConversation.created_at.desc())
        .limit(clamped)
    ).all()
    return [
        AiConversationSummary(
            id=conv.id,
            title=conv.title,
            message_count=int(msg_count or 0),
            created_at=conv.created_at,
            updated_at=conv.updated_at,
        )
        for conv, msg_count in rows
    ]


def get_conversation(
    session: Session,
    actor: AuthenticatedUser,
    conversation_id: uuid.UUID,
) -> AiConversationDetail:
    """Load a conversation and its messages strictly owned by `actor`."""
    conv = _get_owned_conversation(session, actor, conversation_id)
    messages = session.scalars(
        select(AiMessage)
        .where(AiMessage.conversation_id == conv.id)
        .order_by(AiMessage.created_at.asc(), AiMessage.id.asc())
    ).all()
    return AiConversationDetail(
        conversation=AiConversationSummary(
            id=conv.id,
            title=conv.title,
            message_count=len(messages),
            created_at=conv.created_at,
            updated_at=conv.updated_at,
        ),
        messages=tuple(_to_message_info(m) for m in messages),
    )


def rename_conversation(
    session: Session,
    actor: AuthenticatedUser,
    conversation_id: uuid.UUID,
    *,
    title: str,
) -> AiConversationSummary:
    """Rename a conversation owned by `actor`."""
    conv = _get_owned_conversation(session, actor, conversation_id)
    cleaned = _clean_title(title)
    conv.title = cleaned
    conv.updated_at = datetime.now(timezone.utc)
    msg_count = session.scalar(
        select(func.count()).select_from(AiMessage).where(AiMessage.conversation_id == conv.id)
    ) or 0
    session.commit()
    session.refresh(conv)
    return AiConversationSummary(
        id=conv.id,
        title=conv.title,
        message_count=int(msg_count),
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


def delete_conversation(
    session: Session,
    actor: AuthenticatedUser,
    conversation_id: uuid.UUID,
) -> None:
    """Delete a conversation and its messages strictly owned by `actor`."""
    conv = _get_owned_conversation(session, actor, conversation_id)
    session.delete(conv)
    session.commit()


def append_message(
    session: Session,
    actor: AuthenticatedUser,
    conversation_id: uuid.UUID,
    *,
    role: MessageRole,
    content: str,
    evidence_json: dict[str, Any] | None = None,
) -> AiMessageInfo:
    """Append a sanitized message to a conversation owned by `actor`."""
    conv = _get_owned_conversation(session, actor, conversation_id)
    cleaned_content = (content or "").strip()
    if not cleaned_content:
        raise AiError("Message content cannot be empty.", "invalid_message")

    msg = AiMessage(
        conversation_id=conv.id,
        role=role,
        content=_redact_secrets(cleaned_content),
        evidence_json=_sanitize_json(evidence_json) if evidence_json is not None else None,
    )
    conv.updated_at = datetime.now(timezone.utc)
    session.add(msg)
    session.commit()
    session.refresh(msg)
    return _to_message_info(msg)


def ask_assistant(
    session: Session,
    actor: AuthenticatedUser,
    *,
    question: str,
    conversation_id: uuid.UUID | None = None,
    dataset_id: uuid.UUID | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    chat_provider: ChatCompletionProvider | None = None,
    top_k: int = 5,
    settings: Settings | None = None,
) -> AskAssistantResult:
    """Run grounded RAG + live evidence Q&A and persist user/assistant turns atomically."""
    _require_active_actor(actor)
    cleaned_q = " ".join((question or "").split())
    if not cleaned_q:
        raise AiError("Please enter a question for the assistant.", "invalid_question")
    if len(cleaned_q) > 4000:
        raise AiError("Question must be 4000 characters or fewer.", "invalid_question")

    if dataset_id is not None and not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    created_new = False
    if conversation_id is not None:
        conv = _get_owned_conversation(session, actor, conversation_id)
        prior_msgs = session.scalars(
            select(AiMessage)
            .where(AiMessage.conversation_id == conv.id)
            .order_by(AiMessage.created_at.asc(), AiMessage.id.asc())
        ).all()
        history = [(m.role.value, m.content) for m in prior_msgs[-6:]]
    else:
        conv = AiConversation(
            user_id=actor.id,
            title=_clean_title(cleaned_q[:80], default="New Conversation"),
        )
        session.add(conv)
        session.flush()
        history = []
        created_new = True

    try:
        response = orchestrate_question(
            session,
            actor,
            question=cleaned_q,
            dataset_id=dataset_id,
            history=history,
            embedding_provider=embedding_provider,
            chat_provider=chat_provider,
            top_k=top_k,
            settings=settings,
        )

        now = datetime.now(timezone.utc)
        user_msg = AiMessage(
            conversation_id=conv.id,
            role=MessageRole.USER,
            content=_redact_secrets(cleaned_q),
            evidence_json={"dataset_id": str(dataset_id)} if dataset_id else None,
        )
        evidence_payload = _sanitize_json(
            {
                "dataset_id": str(dataset_id) if dataset_id else None,
                "evidence_coverage": response.evidence_coverage,
                "degraded_mode": response.degraded_mode,
                "degraded_reason": response.degraded_reason,
                "model_used": response.model_used,
                "error_state": response.error_state,
                "citations": [c.to_dict() for c in response.citations],
                "evidence_references": list(response.evidence_references),
            }
        )
        assistant_msg = AiMessage(
            conversation_id=conv.id,
            role=MessageRole.ASSISTANT,
            content=_redact_secrets(response.answer),
            evidence_json=evidence_payload,
        )
        conv.updated_at = now
        session.add_all([user_msg, assistant_msg])
        session.commit()
        session.refresh(conv)
        session.refresh(user_msg)
        session.refresh(assistant_msg)
    except Exception:
        session.rollback()
        if created_new:
            logger.info("ask_assistant_rolled_back user_id=%s", actor.id)
        raise

    total_msgs = session.scalar(
        select(func.count()).select_from(AiMessage).where(AiMessage.conversation_id == conv.id)
    ) or 0
    return AskAssistantResult(
        conversation=AiConversationSummary(
            id=conv.id,
            title=conv.title,
            message_count=int(total_msgs),
            created_at=conv.created_at,
            updated_at=conv.updated_at,
        ),
        user_message=_to_message_info(user_msg),
        assistant_message=_to_message_info(assistant_msg),
        response=response,
    )


def ingest_document(
    session: Session,
    actor: AuthenticatedUser,
    *,
    title: str,
    source_type: DocumentSource,
    body: str,
    dataset_id: uuid.UUID | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    chunk_size: int = 400,
    overlap: int = 50,
    settings: Settings | None = None,
) -> DocumentDetail:
    """Normalize, chunk, optionally embed, and persist a knowledge document transactionally."""
    _require_active_actor(actor)
    if dataset_id is not None:
        if not user_can_write_dataset(session, actor, dataset_id):
            raise PermissionDenied("Dataset not found or you do not have write permission.")
    elif actor.role not in {UserRole.ADMIN, UserRole.DATA_ENGINEER, UserRole.DATA_ANALYST}:
        raise PermissionDenied("You do not have permission to ingest documentation.")

    cleaned_title = _clean_title(title)
    chunks = chunk_text(body, chunk_size=chunk_size, overlap=overlap)
    if not chunks:
        raise AiError("Document content cannot be empty.", "empty_document")

    cfg = settings or get_settings()
    active_embedder = embedding_provider if embedding_provider is not None else OpenAIEmbeddingClient(settings=cfg)

    vectors: list[list[float] | None] = [None] * len(chunks)
    try:
        raw_vecs = active_embedder.embed_texts([c.content for c in chunks])
        if len(raw_vecs) != len(chunks):
            raise AiError("Embedding count did not match document chunk count.", "embedding_api_error")
        vectors = [
            validate_embedding_vector(v, expected_dimensions=REQUIRED_EMBEDDING_DIMENSIONS)
            for v in raw_vecs
        ]
    except AiError as exc:
        if exc.code not in {"missing_api_key", "embedding_api_error"}:
            raise
        # Never insert fake/zero embeddings when OpenAI is offline; store NULL for keyword fallback
        logger.info("document_ingest_without_embeddings reason=%s", exc.code)
        vectors = [None] * len(chunks)

    doc = Document(
        title=cleaned_title,
        source_type=source_type,
        body=_redact_secrets(body.strip()),
        owner_id=actor.id,
        dataset_id=dataset_id,
    )
    try:
        session.add(doc)
        session.flush()
        chunk_rows: list[DocumentChunk] = []
        for ch, vec in zip(chunks, vectors):
            row = DocumentChunk(
                document_id=doc.id,
                chunk_index=ch.chunk_index,
                content=_redact_secrets(ch.content),
                embedding=vec,
                token_count=ch.token_count,
            )
            session.add(row)
            chunk_rows.append(row)
        session.commit()
        session.refresh(doc)
        for row in chunk_rows:
            session.refresh(row)
    except Exception:
        session.rollback()
        raise

    return _to_document_detail(doc, chunk_rows)


def list_documents(
    session: Session,
    actor: AuthenticatedUser,
    *,
    dataset_id: uuid.UUID | None = None,
    limit: int = 100,
) -> list[DocumentSummary]:
    """List knowledge documents readable by `actor`."""
    if not actor.is_active:
        return []
    if dataset_id is not None and not user_can_read_dataset(session, actor, dataset_id):
        raise PermissionDenied("Dataset not found or you do not have access to it.")

    clamped = max(1, min(limit, 200))
    stmt = (
        select(Document, User.role)
        .join(User, User.id == Document.owner_id)
        .order_by(Document.updated_at.desc(), Document.created_at.desc())
        .limit(clamped)
    )
    if dataset_id is not None:
        stmt = stmt.where(Document.dataset_id == dataset_id)

    rows = session.execute(stmt).all()
    summaries: list[DocumentSummary] = []
    for doc, owner_role in rows:
        if not user_can_read_document(session, actor, doc, owner_role=owner_role):
            continue
        chunks = session.scalars(select(DocumentChunk).where(DocumentChunk.document_id == doc.id)).all()
        summaries.append(_to_document_summary(doc, chunks))
    return summaries


def get_document(
    session: Session,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
) -> DocumentDetail:
    """Return full document metadata and chunks after read authorization."""
    _require_active_actor(actor)
    row = session.execute(
        select(Document, User.role).join(User, User.id == Document.owner_id).where(Document.id == document_id)
    ).one_or_none()
    if row is None or not user_can_read_document(session, actor, row[0], owner_role=row[1]):
        raise PermissionDenied("Document not found or you do not have access to it.")
    doc = row[0]
    chunks = session.scalars(
        select(DocumentChunk)
        .where(DocumentChunk.document_id == doc.id)
        .order_by(DocumentChunk.chunk_index.asc())
    ).all()
    return _to_document_detail(doc, chunks)


def delete_document(
    session: Session,
    actor: AuthenticatedUser,
    document_id: uuid.UUID,
) -> None:
    """Delete a knowledge document if `actor` owns it, can write its dataset, or is ADMIN."""
    _require_active_actor(actor)
    doc = session.get(Document, document_id)
    if doc is None:
        raise PermissionDenied("Document not found or you do not have permission to delete it.")

    allowed = actor.role == UserRole.ADMIN or doc.owner_id == actor.id
    if not allowed and doc.dataset_id is not None:
        allowed = user_can_write_dataset(session, actor, doc.dataset_id)
    if not allowed:
        raise PermissionDenied("You do not have permission to delete this document.")

    session.delete(doc)
    session.commit()


def user_can_write_document(
    session: Session,
    actor: AuthenticatedUser,
    *,
    dataset_id: uuid.UUID | None,
) -> bool:
    if not actor.is_active:
        return False
    if dataset_id is not None:
        return user_can_write_dataset(session, actor, dataset_id)
    return True


def allowed_document_sources_for_actor(actor: AuthenticatedUser) -> tuple[DocumentSource, ...]:
    """Return document source types appropriate for the signed-in user."""
    if actor.role == UserRole.ADMIN:
        return tuple(DocumentSource)
    return tuple(src for src in DocumentSource if src != DocumentSource.SYSTEM_RESERVED) if hasattr(
        DocumentSource, "SYSTEM_RESERVED"
    ) else tuple(DocumentSource)


def _require_active_actor(actor: AuthenticatedUser) -> None:
    if not actor.is_active:
        raise PermissionDenied("Active account is required.")


def _get_owned_conversation(
    session: Session,
    actor: AuthenticatedUser,
    conversation_id: uuid.UUID,
) -> AiConversation:
    _require_active_actor(actor)
    conv = session.scalar(
        select(AiConversation).where(
            AiConversation.id == conversation_id,
            AiConversation.user_id == actor.id,
        )
    )
    if conv is None:
        raise PermissionDenied("Conversation not found or access denied.")
    return conv


def _clean_title(raw: str, *, default: str | None = None) -> str:
    cleaned = " ".join((raw or "").split())
    if not cleaned:
        if default is not None:
            return default
        raise AiError("Title cannot be empty.", "invalid_title")
    if len(cleaned) > 200:
        return cleaned[:197] + "..."
    return cleaned


def _redact_secrets(text: str) -> str:
    cfg_key = get_settings().openai_api_key.strip()
    return sanitize_api_error_message(text, cfg_key) if len(text) <= 400 and cfg_key and cfg_key in text else _redact_long(text, cfg_key)


def _redact_long(text: str, api_key: str) -> str:
    out = _SECRET_TOKEN_RE.sub("[REDACTED]", text)
    if api_key and len(api_key) >= 4:
        out = out.replace(api_key, "[REDACTED]")
    return out


def _sanitize_json(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {str(k): _sanitize_json(v) for k, v in payload.items()}
    if isinstance(payload, list):
        return [_sanitize_json(v) for v in payload]
    if isinstance(payload, tuple):
        return [_sanitize_json(v) for v in payload]
    if isinstance(payload, str):
        return _redact_secrets(payload)
    return payload


def _to_message_info(m: AiMessage) -> AiMessageInfo:
    return AiMessageInfo(
        id=m.id,
        conversation_id=m.conversation_id,
        role=m.role,
        content=m.content,
        evidence_json=dict(m.evidence_json) if m.evidence_json is not None else None,
        created_at=m.created_at,
    )


def _to_document_summary(doc: Document, chunks: Sequence_like[DocumentChunk]) -> DocumentSummary:
    embedded = sum(1 for c in chunks if c.embedding is not None)
    return DocumentSummary(
        id=doc.id,
        title=doc.title,
        source_type=doc.source_type,
        dataset_id=doc.dataset_id,
        owner_id=doc.owner_id,
        chunk_count=len(chunks),
        embedded_chunk_count=embedded,
        embeddings_ready=len(chunks) > 0 and embedded == len(chunks),
        created_at=doc.created_at,
        updated_at=doc.updated_at,
    )


def _to_document_detail(doc: Document, chunks: Sequence_like[DocumentChunk]) -> DocumentDetail:
    return DocumentDetail(
        summary=_to_document_summary(doc, chunks),
        body=doc.body,
        chunks=tuple(
            DocumentChunkInfo(
                id=c.id,
                chunk_index=c.chunk_index,
                content=c.content,
                token_count=c.token_count,
                has_embedding=c.embedding is not None,
                created_at=c.created_at,
            )
            for c in chunks
        ),
    )


Sequence_like = Any
_SYSTEM_NOTE = SYSTEM_DOCUMENT_SOURCES
