"""Integration tests for AI service, pgvector RAG, real IDQ evidence, and security isolation."""

from __future__ import annotations

import hashlib
import math
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.ai.embeddings import EMBEDDING_MODEL, REQUIRED_EMBEDDING_DIMENSIONS, EmbeddingProvider
from backend.ai.orchestrator import ChatCompletionProvider, ChatTurnResult
from backend.cleaning.operations import OperationSpec
from backend.core.config import Settings
from backend.database.models import (
    AccessPermission,
    AiConversation,
    AiMessage,
    Document,
    DocumentChunk,
    DocumentSource,
    MessageRole,
    PipelineBusinessStatus,
    PipelineLog,
    PipelineRun,
    PipelineTaskRun,
    RuleSeverity,
    QualityDimension,
    LogLevel,
    TaskStatus,
    UserRole,
)
from backend.ingestion.storage import LocalDatasetStorage
from backend.ml.anomaly_detector import AnomalyDetectionConfig
from backend.quality.rules import RuleSpec
from backend.services.ai_service import (
    append_message,
    ask_assistant,
    create_conversation,
    delete_conversation,
    delete_document,
    get_conversation,
    get_document,
    ingest_document,
    list_conversations,
    list_documents,
    rename_conversation,
)
from backend.services.analytics_service import run_analytics
from backend.services.anomaly_service import run_anomaly_detection
from backend.services.auth_service import create_user
from backend.services.cleaning_service import apply_cleaning
from backend.services.dataset_service import grant_dataset_access, upload_dataset
from backend.services.errors import AiError, PermissionDenied
from backend.services.pipeline_service import create_pipeline
from backend.services.profiling_service import run_profiling
from backend.services.quality_service import create_validation_rule, run_validation


class _FakeEmbedder(EmbeddingProvider):
    model_name = EMBEDDING_MODEL
    dimensions = REQUIRED_EMBEDDING_DIMENSIONS

    def embed_texts(self, texts):
        vecs = []
        for t in texts:
            v = [0.0] * self.dimensions
            lower = t.lower()
            v[0] = 2.0 if "quality" in lower or "completeness" in lower else 0.1
            v[1] = 2.0 if "anomaly" in lower or "outlier" in lower else 0.1
            digest = hashlib.sha256(lower.encode("utf-8")).digest()
            for idx in range(8):
                v[8 + idx] = 0.05 * (digest[idx] / 255.0)
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            vecs.append([x / norm for x in v])
        return vecs


class _GroundedFakeChat(ChatCompletionProvider):
    model_name = "gpt-4o-mini"

    def __init__(self) -> None:
        self.seen_messages: list[list[dict[str, str]]] = []

    def complete(self, messages):
        self.seen_messages.append(list(messages))
        return ChatTurnResult(
            content="Observed Live Facts: Validation & anomaly evidence analyzed from LIVE_IDQ_EVIDENCE.",
            model=self.model_name,
        )


def test_full_rag_real_evidence_authorization_and_conversation_isolation(db: Session, tmp_path) -> None:
    engineer = create_user(
        db,
        email="ai-int-eng@example.com",
        username="aiinteng",
        full_name="AI Integration Engineer",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    outsider = create_user(
        db,
        email="ai-int-out@example.com",
        username="aiintout",
        full_name="AI Outsider",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    reader = create_user(
        db,
        email="ai-int-read@example.com",
        username="aiintread",
        full_name="AI Reader",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )

    storage = LocalDatasetStorage(tmp_path)
    csv_bytes = (
        b"order_id,region,amount\n"
        b"1,North,10.0\n"
        b"1,North,10.0\n"
        b"2,South,25.0\n"
        b"3,East,\n"
        b"4,West,5000.0\n"
    )
    ds = upload_dataset(
        db,
        engineer,
        filename="orders_ai.csv",
        data=csv_bytes,
        dataset_name="Orders AI Dataset",
        storage=storage,
    )

    # Populate all IDQ evidence sources via real domain services
    run_profiling(db, engineer, ds.id, storage=storage)
    create_validation_rule(
        db,
        engineer,
        ds.id,
        name="amount_not_null",
        dimension=QualityDimension.COMPLETENESS,
        rule_type="not_null",
        column_name="amount",
        severity=RuleSeverity.CRITICAL,
        weight=50.0,
    )
    run_validation(db, engineer, ds.id, storage=storage)
    apply_cleaning(
        db,
        engineer,
        ds.id,
        [OperationSpec("remove_duplicates", {"keep": "first"})],
        approved=True,
        storage=storage,
    )
    run_analytics(db, engineer, ds.id, storage=storage)
    run_anomaly_detection(
        db,
        engineer,
        ds.id,
        config=AnomalyDetectionConfig(zscore_threshold=1.5),
        storage=storage,
    )

    pipe = create_pipeline(
        db,
        engineer,
        name="AI Evidence Pipeline",
        description="Pipeline for AI evidence test",
        dataset_id=ds.id,
    )
    now = datetime.now(timezone.utc)
    prun = PipelineRun(
        id=uuid.uuid4(),
        pipeline_id=pipe.id,
        dataset_id=ds.id,
        airflow_dag_id="data_quality_pipeline",
        airflow_dag_run_id="idq_ai_ev_1",
        business_status=PipelineBusinessStatus.FAILED,
        triggered_by=engineer.id,
        started_at=now - timedelta(seconds=10),
        finished_at=now,
        error_message="Simulated pipeline task failure",
    )
    db.add(prun)
    db.flush()
    db.add(
        PipelineTaskRun(
            pipeline_run_id=prun.id,
            task_id="clean_dataset",
            status=TaskStatus.FAILED,
            try_number=1,
            error_message="Simulated cleaning error",
        )
    )
    db.add(
        PipelineLog(
            pipeline_run_id=prun.id,
            level=LogLevel.ERROR,
            message="Cleaning step failed cleanly.",
        )
    )
    db.commit()

    embedder = _FakeEmbedder()
    chat = _GroundedFakeChat()

    # Ingest dataset-linked knowledge doc with real embeddings persisted in pgvector
    doc = ingest_document(
        db,
        engineer,
        title="Orders Completeness Runbook",
        source_type=DocumentSource.DATASET_DOCUMENTATION,
        body=" ".join(["Completeness failures on amount column require upstream null checks."] * 15),
        dataset_id=ds.id,
        embedding_provider=embedder,
        chunk_size=25,
        overlap=5,
    )
    assert doc.summary.chunk_count >= 2
    assert doc.summary.embeddings_ready is True

    # Ask assistant (creates conversation + persists user & assistant messages with citations)
    ask_res = ask_assistant(
        db,
        engineer,
        question="Summarize validation critical failures, cleaning, anomalies, and pipeline errors.",
        dataset_id=ds.id,
        embedding_provider=embedder,
        chat_provider=chat,
    )
    assert ask_res.response.degraded_mode is False
    assert ask_res.response.evidence_coverage == "strong"
    citation_types = {c.source_type for c in ask_res.response.citations}
    assert {
        "dataset",
        "profiling_snapshot",
        "validation_run",
        "cleaning_run",
        "analytics_run",
        "anomaly_run",
        "pipeline_run",
    }.issubset(citation_types)
    assert any(st.startswith("document:") for st in citation_types)
    assert ask_res.assistant_message.evidence_json is not None
    assert len(ask_res.assistant_message.evidence_json["citations"]) == len(ask_res.response.citations)

    # Verify prompt received actual IDQ numbers (from LIVE_IDQ_EVIDENCE)
    sent_prompt = chat.seen_messages[0][1]["content"]
    assert "amount_not_null" in sent_prompt
    assert "AI Evidence Pipeline" in sent_prompt

    # Conversation ownership & isolation: outsider cannot read, rename, append, ask into, or delete
    assert list_conversations(db, outsider) == []
    with pytest.raises(PermissionDenied):
        get_conversation(db, outsider, ask_res.conversation.id)
    with pytest.raises(PermissionDenied):
        rename_conversation(db, outsider, ask_res.conversation.id, title="Hijacked")
    with pytest.raises(PermissionDenied):
        append_message(db, outsider, ask_res.conversation.id, role=MessageRole.USER, content="Hijack")
    with pytest.raises(PermissionDenied):
        ask_assistant(
            db,
            outsider,
            question="Leak history",
            conversation_id=ask_res.conversation.id,
            embedding_provider=embedder,
            chat_provider=chat,
        )
    with pytest.raises(PermissionDenied):
        delete_conversation(db, outsider, ask_res.conversation.id)

    # Outsider cannot ask about or ingest documentation on unauthorized dataset
    with pytest.raises(PermissionDenied):
        ask_assistant(db, outsider, question="Show scores", dataset_id=ds.id, chat_provider=chat)
    with pytest.raises(PermissionDenied):
        ingest_document(
            db,
            outsider,
            title="Unauthorized Doc",
            source_type=DocumentSource.DATASET_DOCUMENTATION,
            body="Should fail",
            dataset_id=ds.id,
        )
    assert list_documents(db, outsider) == []

    # Shared READ user can read dataset docs and ask questions, but cannot write or delete docs
    grant_dataset_access(db, engineer, ds.id, target_user_id=reader.id, permission=AccessPermission.READ)
    assert len(list_documents(db, reader, dataset_id=ds.id)) == 1
    assert get_document(db, reader, doc.summary.id).summary.id == doc.summary.id
    with pytest.raises(PermissionDenied):
        ingest_document(
            db,
            reader,
            title="ReadOnly Write Attempt",
            source_type=DocumentSource.DATASET_DOCUMENTATION,
            body="Should fail",
            dataset_id=ds.id,
        )
    with pytest.raises(PermissionDenied):
        delete_document(db, reader, doc.summary.id)

    # Rename & delete conversation works for owner and cascades messages
    renamed = rename_conversation(db, engineer, ask_res.conversation.id, title="Orders Review")
    assert renamed.title == "Orders Review"
    delete_conversation(db, engineer, ask_res.conversation.id)
    assert db.get(AiConversation, ask_res.conversation.id) is None
    assert db.scalar(select(AiMessage.id).where(AiMessage.conversation_id == ask_res.conversation.id)) is None

    # Delete document cascades chunks
    delete_document(db, engineer, doc.summary.id)
    assert db.get(Document, doc.summary.id) is None
    assert db.scalar(select(DocumentChunk.id).where(DocumentChunk.document_id == doc.summary.id)) is None


def test_offline_document_ingestion_and_api_key_redaction(db: Session, tmp_path) -> None:
    user = create_user(
        db,
        email="ai-int-off@example.com",
        username="aiintoff",
        full_name="Offline User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    offline_settings = Settings(app_env="development", openai_api_key="")
    doc = ingest_document(
        db,
        user,
        title="Offline Metric Guide",
        source_type=DocumentSource.BUSINESS_DEFINITION,
        body="Gross margin metric definition for offline keyword retrieval.",
        settings=offline_settings,
    )
    # Missing API key never fabricates zero/fake embeddings; embedding stays NULL
    assert doc.summary.chunk_count == 1
    assert doc.summary.embedded_chunk_count == 0
    assert doc.summary.embeddings_ready is False
    assert doc.chunks[0].has_embedding is False

    # Asking offline still persists conversation and returns deterministic evidence/keyword summary
    res = ask_assistant(
        db,
        user,
        question="What is gross margin?",
        settings=offline_settings,
    )
    assert res.response.degraded_mode is True
    assert res.response.model_used is None
    assert res.assistant_message.evidence_json is not None
    assert res.assistant_message.evidence_json["degraded_mode"] is True
    assert any(c["retrieval_method"] == "keyword" for c in res.assistant_message.evidence_json["citations"])

    # Secret sk-... tokens accidentally echoed in user messages are redacted before DB persistence
    conv = create_conversation(db, user, title="Secret Check")
    msg = append_message(
        db,
        user,
        conv.id,
        role=MessageRole.USER,
        content="Here is my accidental key sk-accidental1234567890abcdef",
    )
    assert "sk-accidental1234567890abcdef" not in msg.content
    assert "[REDACTED]" in msg.content

    # Empty document raises AiError cleanly without partial Document persistence
    before_count = db.query(Document).count()
    with pytest.raises(AiError):
        ingest_document(
            db,
            user,
            title="Empty",
            source_type=DocumentSource.BUSINESS_DEFINITION,
            body="   \n\t  ",
            settings=offline_settings,
        )
    assert db.query(Document).count() == before_count
