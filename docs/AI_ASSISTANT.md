# Grounded GenAI Assistant Architecture (Phase 10)

The Intelligent Data Quality & Pipeline Monitoring System includes an evidence-grounded AI Assistant backed by pgvector RAG retrieval and read-only live IDQ service telemetry.

---

## 1. Module Overview

- **[backend/ai/chunking.py](../backend/ai/chunking.py)**: Unicode NFC normalization, `tiktoken` (`cl100k_base`) token counting with a bounded HTTP fetch timeout and offline estimation fallback, deterministic overlapping chunking (`chunk_index`, `token_count`), and input-size limits.
- **[backend/ai/embeddings.py](../backend/ai/embeddings.py)**: `EmbeddingProvider` ABC and `OpenAIEmbeddingClient` using the official OpenAI SDK (`openai==3.60.0`), pinned to `text-embedding-3-small` (`1536` dimensions matching `document_chunks.embedding` `vector(1536)`), batch indexing, missing API key detection, and API key redaction (`[REDACTED]`).
- **[backend/ai/retriever.py](../backend/ai/retriever.py)**: Authorized pgvector `cosine_distance` similarity search excluding `NULL` embeddings, filtering dataset-linked docs via `user_can_read_dataset`, isolating unscoped docs (`dataset_id IS NULL`) to owner / `ADMIN` / `ADMIN`-authored `SYSTEM_DOCUMENT_SOURCES`, with automatic keyword fallback.
- **[backend/ai/evidence.py](../backend/ai/evidence.py)**: Collects bounded, authorized live facts from existing services (`dataset_service`, `profiling_service`, `quality_service`, `cleaning_service`, `analytics_service`, `anomaly_service`, `pipeline_service`) without loading entire dataset files or exposing user secrets.
- **[backend/ai/orchestrator.py](../backend/ai/orchestrator.py)**: `OpenAIChatClient` (configurable `OPENAI_CHAT_MODEL`) + `orchestrate_question`, enforcing strict prompt-injection fencing (`<LIVE_IDQ_EVIDENCE>`, `<RETRIEVED_DOCUMENTATION>`, `<USER_QUESTION>`), typed citations (`AiResponse`), and deterministic **Offline / Degraded Mode** when `OPENAI_API_KEY` is unset or unreachable.
- **[backend/services/ai_service.py](../backend/services/ai_service.py)**: Transaction-owning application service managing `ai_conversations`, `ai_messages` (`evidence_json`), and `documents` / `document_chunks` with strict `AiConversation.user_id == actor.id` ownership checks.
- **[frontend/ui/assistant_view.py](../frontend/ui/assistant_view.py)**: Streamlit **AI Assistant** page with dataset scope selector, conversation creation/selection/rename/deletion, grounded chat history with expandable **Evidence & Citations**, and Knowledge Base document management.

---

## 2. Security & Grounding Guarantees

- **Conversation isolation**: Every conversation read, rename, append, and delete checks `AiConversation.user_id == actor.id`.
- **Dataset authorization**: Evidence collection and vector retrieval verify `user_can_read_dataset(session, actor, dataset_id)` before loading dataset metadata or chunks; dataset document ingestion/deletion requires write permission (`user_can_write_dataset`, owner, or `ADMIN`).
- **No raw LLM SQL execution**: The assistant never generates or executes raw SQL against `idq_app` tables.
- **Prompt injection resistance**: Retrieved chunks, logs, and user inputs are serialized inside explicit untrusted-data fences with tag-escape filtering.
- **No fabricated metrics**: Numeric scores, counts, and pipeline states come strictly from live PostgreSQL records (`ai_messages.evidence_json`); when offline (`OPENAI_API_KEY=""`), responses return deterministic observed facts without pretending an LLM synthesized them.
- **Credential safety**: `OPENAI_API_KEY` lives exclusively in backend `Settings` (`backend/core/config.py`), is never stored in `st.session_state` or PostgreSQL, and `sk-...` tokens are redacted from exceptions, logs, and stored messages.
