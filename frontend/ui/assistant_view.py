"""Streamlit AI Assistant page for grounded Q&A, evidence inspection, and knowledge base docs."""

from __future__ import annotations

import uuid
from typing import Any

import streamlit as st

from backend.database.models import DocumentSource, MessageRole, UserRole
from backend.services.ai_service import (
    ask_assistant,
    create_conversation,
    delete_conversation,
    delete_document,
    get_ai_availability,
    get_conversation,
    get_document,
    ingest_document,
    list_conversations,
    list_documents,
    rename_conversation,
)
from backend.services.auth_service import AuthenticatedUser
from backend.services.dataset_service import list_datasets
from backend.services.errors import AiError, PermissionDenied
from frontend.ui.db import DatabaseUnavailable, call_db


def render_assistant(user: AuthenticatedUser) -> None:
    st.title("AI Assistant")
    st.caption(
        "Evidence-grounded assistant backed by live PostgreSQL results and authorized knowledge-base retrieval."
    )

    availability = get_ai_availability()
    if availability.openai_configured:
        st.success(availability.message)
    else:
        st.warning(availability.message)

    try:
        datasets, _total_ds = call_db(list_datasets, user, limit=200, offset=0)
        conversations = call_db(list_conversations, user, limit=50)
    except DatabaseUnavailable as exc:
        st.error(str(exc))
        return

    tab_chat, tab_kb = st.tabs(["Chat Assistant", "Knowledge Base"])

    with tab_chat:
        _render_chat_tab(user, datasets, conversations, openai_configured=availability.openai_configured)

    with tab_kb:
        _render_knowledge_base_tab(user, datasets)


def _render_chat_tab(
    user: AuthenticatedUser,
    datasets: list[Any],
    conversations: list[Any],
    *,
    openai_configured: bool,
) -> None:
    ds_options: dict[str, uuid.UUID | None] = {"All accessible datasets (Platform overview)": None}
    for ds in datasets:
        ds_options[f"{ds.name} ({ds.original_filename}) — {str(ds.id)[:8]}"] = ds.id

    top_left, top_right = st.columns([2, 1])
    selected_ds_label = top_left.selectbox(
        "Dataset context",
        list(ds_options.keys()),
        key="ai_dataset_context",
    )
    selected_dataset_id = ds_options[selected_ds_label]

    if top_right.button("New conversation", key="ai_new_conv_btn"):
        try:
            created = call_db(create_conversation, user, title="New Conversation")
            st.session_state["ai_selected_conv_id"] = str(created.id)
            st.rerun()
        except (DatabaseUnavailable, PermissionDenied, AiError) as exc:
            st.error(str(exc))
            return

    active_conv_id: uuid.UUID | None = None
    if conversations:
        conv_map = {
            f"{c.title} ({c.message_count} msgs) — {str(c.id)[:8]}": c for c in conversations
        }
        conv_labels = list(conv_map.keys())
        default_idx = 0
        remembered = st.session_state.get("ai_selected_conv_id")
        if remembered:
            for idx, conv_obj in enumerate(conv_map.values()):
                if str(conv_obj.id) == str(remembered):
                    default_idx = idx
                    break
        chosen_label = st.selectbox(
            "Conversation history",
            conv_labels,
            index=default_idx,
            key="ai_conv_select",
        )
        chosen_conv = conv_map[chosen_label]
        active_conv_id = chosen_conv.id
        st.session_state["ai_selected_conv_id"] = str(active_conv_id)

        col_ren, col_del = st.columns(2)
        with col_ren.expander("Rename conversation"):
            new_title = st.text_input("New title", value=chosen_conv.title, key=f"ai_ren_title_{active_conv_id}")
            if st.button("Save title", key=f"ai_ren_btn_{active_conv_id}"):
                try:
                    call_db(rename_conversation, user, active_conv_id, title=new_title)
                    st.success("Conversation renamed.")
                    st.rerun()
                except (DatabaseUnavailable, PermissionDenied, AiError) as exc:
                    st.error(str(exc))

        with col_del.expander("Delete conversation"):
            confirm = st.checkbox("Confirm delete this conversation", key=f"ai_del_confirm_{active_conv_id}")
            if st.button("Delete conversation", key=f"ai_del_btn_{active_conv_id}", disabled=not confirm):
                try:
                    call_db(delete_conversation, user, active_conv_id)
                    st.session_state.pop("ai_selected_conv_id", None)
                    st.success("Conversation deleted.")
                    st.rerun()
                except (DatabaseUnavailable, PermissionDenied, AiError) as exc:
                    st.error(str(exc))
    else:
        st.info("No conversations yet. Ask a question below or click 'New conversation' to start.")

    st.divider()

    # Load and display messages for the selected conversation
    if active_conv_id is not None:
        try:
            detail = call_db(get_conversation, user, active_conv_id)
        except (DatabaseUnavailable, PermissionDenied) as exc:
            st.error(str(exc))
            return

        if not detail.messages:
            st.caption("This conversation has no messages yet.")
        for msg in detail.messages:
            role_label = "user" if msg.role == MessageRole.USER else "assistant"
            with st.chat_message(role_label):
                st.markdown(msg.content)
                if msg.role == MessageRole.ASSISTANT and msg.evidence_json:
                    _render_evidence_details(msg.evidence_json, msg_id=str(msg.id))
    elif not openai_configured:
        st.caption("Offline mode returns observed PostgreSQL facts and keyword-matched documentation without inventing LLM answers.")

    # Question form
    question = st.text_area(
        "Ask a question about your datasets, quality scores, cleaning runs, anomalies, pipelines, or documentation",
        key="ai_question_input",
        height=90,
        placeholder="e.g., What is the latest validation quality score and are there any high-severity anomalies?",
    )
    if st.button("Ask assistant", type="primary", key="ai_ask_btn"):
        with st.spinner("Collecting authorized IDQ evidence and generating response..."):
            try:
                result = call_db(
                    ask_assistant,
                    user,
                    question=question,
                    conversation_id=active_conv_id,
                    dataset_id=selected_dataset_id,
                )
            except (DatabaseUnavailable, PermissionDenied, AiError) as exc:
                st.error(str(exc))
                return
        st.session_state["ai_selected_conv_id"] = str(result.conversation.id)
        st.rerun()


def _render_evidence_details(evidence_json: dict[str, Any], *, msg_id: str) -> None:
    coverage = evidence_json.get("evidence_coverage", "unknown")
    degraded = bool(evidence_json.get("degraded_mode", False))
    model_used = evidence_json.get("model_used")
    status_parts = [f"Coverage: `{coverage}`"]
    if degraded:
        status_parts.append("Mode: `Offline / Degraded`")
    elif model_used:
        status_parts.append(f"Model: `{model_used}`")
    st.caption(" · ".join(status_parts))

    citations = evidence_json.get("citations") or []
    evidence_refs = evidence_json.get("evidence_references") or []
    with st.expander(f"Evidence & Citations ({len(citations)} sources)", expanded=False):
        if citations:
            st.dataframe(
                [
                    {
                        "Evidence Type": c.get("source_type"),
                        "Source Identifier": c.get("source_id"),
                        "Label": c.get("label"),
                        "Dataset": c.get("dataset_id") or "Platform / System",
                        "Timestamp": c.get("timestamp") or "—",
                        "Retrieval": c.get("retrieval_method") or "live_db",
                        "Similarity": (
                            f"{float(c['similarity_score']):.3f}"
                            if c.get("similarity_score") is not None
                            else "—"
                        ),
                    }
                    for c in citations
                ],
                hide_index=True,
                width="stretch",
            )
        else:
            st.info("No matching citations or live evidence records were found for this turn.")

        if evidence_refs:
            st.json(evidence_refs, expanded=False)


def _render_knowledge_base_tab(user: AuthenticatedUser, datasets: list[Any]) -> None:
    st.subheader("Knowledge Base Documents")
    can_upload_system = user.role in {UserRole.ADMIN, UserRole.DATA_ENGINEER, UserRole.DATA_ANALYST}
    writable_datasets = [ds for ds in datasets]  # Service enforces write authorization on ingest_document

    if can_upload_system:
        with st.expander("Add documentation to knowledge base", expanded=False):
            doc_title = st.text_input("Document title", key="kb_doc_title")
            doc_source = st.selectbox(
                "Source type",
                [s.value for s in DocumentSource],
                key="kb_doc_source",
            )
            link_opts: dict[str, uuid.UUID | None] = {"Unscoped (personal or admin system doc)": None}
            for ds in writable_datasets:
                link_opts[f"{ds.name} ({ds.original_filename}) — {str(ds.id)[:8]}"] = ds.id
            chosen_link = st.selectbox("Linked dataset (optional)", list(link_opts.keys()), key="kb_doc_dataset")
            doc_body = st.text_area("Document content", height=160, key="kb_doc_body")
            if st.button("Ingest document", type="primary", key="kb_ingest_btn"):
                with st.spinner("Chunking and indexing document..."):
                    try:
                        created_doc = call_db(
                            ingest_document,
                            user,
                            title=doc_title,
                            source_type=DocumentSource(doc_source),
                            body=doc_body,
                            dataset_id=link_opts[chosen_link],
                        )
                        if created_doc.summary.embeddings_ready:
                            st.success(
                                f"Ingested '{created_doc.summary.title}' ({created_doc.summary.chunk_count} embedded chunks)."
                            )
                        else:
                            st.info(
                                f"Ingested '{created_doc.summary.title}' ({created_doc.summary.chunk_count} chunks stored for keyword search; embeddings skipped offline)."
                            )
                        st.rerun()
                    except (DatabaseUnavailable, PermissionDenied, AiError) as exc:
                        st.error(str(exc))

    try:
        docs = call_db(list_documents, user, limit=100)
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.error(str(exc))
        return

    if not docs:
        st.info("No authorized knowledge-base documents available yet.")
        return

    st.dataframe(
        [
            {
                "Title": d.title,
                "Type": d.source_type.value,
                "Dataset": str(d.dataset_id)[:8] if d.dataset_id else "Unscoped",
                "Chunks": d.chunk_count,
                "Embedded": d.embedded_chunk_count,
                "Updated": d.updated_at.isoformat(),
            }
            for d in docs
        ],
        hide_index=True,
        width="stretch",
    )

    doc_map = {f"{d.title} ({str(d.id)[:8]})": d for d in docs}
    selected_doc_label = st.selectbox("Inspect or delete document", list(doc_map.keys()), key="kb_doc_select")
    selected_doc = doc_map[selected_doc_label]

    try:
        doc_detail = call_db(get_document, user, selected_doc.id)
    except (DatabaseUnavailable, PermissionDenied) as exc:
        st.error(str(exc))
        return

    with st.expander("Document content & chunks", expanded=False):
        st.text(doc_detail.body[:3000])
        st.caption(f"Total chunks: {len(doc_detail.chunks)}")

    confirm_del = st.checkbox("Confirm delete selected document", key=f"kb_del_chk_{selected_doc.id}")
    if st.button("Delete document", key=f"kb_del_btn_{selected_doc.id}", disabled=not confirm_del):
        try:
            call_db(delete_document, user, selected_doc.id)
            st.success("Document deleted.")
            st.rerun()
        except (DatabaseUnavailable, PermissionDenied, AiError) as exc:
            st.error(str(exc))
