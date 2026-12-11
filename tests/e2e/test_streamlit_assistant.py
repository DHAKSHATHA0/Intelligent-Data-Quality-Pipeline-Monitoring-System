"""End-to-end Streamlit UI verification for the AI Assistant page."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from backend.core.config import get_settings
from backend.database.models import UserRole
from backend.database.session import reset_engine
from backend.services.auth_service import create_user
from backend.services.dataset_service import upload_dataset
from backend.services.quality_service import run_validation


@pytest.mark.e2e
def test_streamlit_ai_assistant_offline_chat_kb_and_isolation(db: Session, tmp_path, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "")
    get_settings.cache_clear()
    reset_engine()
    try:
        email = f"ui-ai-{uuid.uuid4().hex[:8]}@example.com"
        username = f"uiai{uuid.uuid4().hex[:6]}"
        user = create_user(
            db,
            email=email,
            username=username,
            full_name="UI AI Engineer",
            password="forest-path-19",
            role=UserRole.DATA_ENGINEER,
        )
        ds = upload_dataset(
            db,
            user,
            filename="ai_ui.csv",
            data=b"id,amount\n1,100.0\n2,200.0\n",
            dataset_name="AI UI Dataset",
        )
        run_validation(db, user, ds.id)

        app = AppTest.from_file("frontend/app.py", default_timeout=60)
        app.run()
        assert not app.exception

        app.text_input(key="login_email").set_value(email).run()
        app.text_input(key="login_password").set_value("forest-path-19").run()
        [b for b in app.button if b.label == "Sign in"][0].click().run()
        assert not app.exception, app.exception

        app.sidebar.radio[0].set_value("AI Assistant").run()
        assert not app.exception, app.exception

        # Offline indicator present, and no OPENAI_API_KEY ever in session_state
        visible = _visible_text(app)
        assert "AI Assistant" in visible
        assert "OPENAI_API_KEY is not configured" in visible
        assert "openai_api_key" not in {k.lower() for k in app.session_state.filtered_state}

        # Ingest a Knowledge Base document via UI
        app.text_input(key="kb_doc_title").set_value("AI UI Quality Handbook").run()
        app.text_area(key="kb_doc_body").set_value("Completeness checks validate missing amounts in datasets.").run()
        [b for b in app.button if b.label == "Ingest document"][0].click().run()
        assert not app.exception, app.exception
        assert "AI UI Quality Handbook" in _visible_text(app)

        # Create a conversation and ask a question in offline/evidence mode
        [b for b in app.button if b.label == "New conversation"][0].click().run()
        assert not app.exception, app.exception

        app.text_area(key="ai_question_input").set_value("What is the validation quality status and handbook note?").run()
        [b for b in app.button if b.label == "Ask assistant"][0].click().run()
        assert not app.exception, app.exception

        after_ask = _visible_text(app)
        assert "Observed Live IDQ Facts" in after_ask
        assert "Evidence & Citations" in after_ask
        assert "AI UI Dataset" in after_ask

        # Verify a second user in a fresh session cannot see user 1's conversation or private doc
        other_email = f"ui-ai-other-{uuid.uuid4().hex[:8]}@example.com"
        create_user(
            db,
            email=other_email,
            username=f"uiaio{uuid.uuid4().hex[:5]}",
            full_name="Other Analyst",
            password="forest-path-19",
            role=UserRole.DATA_ANALYST,
        )
        other_app = AppTest.from_file("frontend/app.py", default_timeout=60)
        other_app.run()
        other_app.text_input(key="login_email").set_value(other_email).run()
        other_app.text_input(key="login_password").set_value("forest-path-19").run()
        [b for b in other_app.button if b.label == "Sign in"][0].click().run()
        other_app.sidebar.radio[0].set_value("AI Assistant").run()
        assert not other_app.exception, other_app.exception

        other_visible = _visible_text(other_app)
        assert "No conversations yet" in other_visible
        assert "AI UI Quality Handbook" not in other_visible
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        reset_engine()


def _visible_text(app) -> str:
    chunks: list[str] = []
    for name in (
        "title",
        "header",
        "subheader",
        "markdown",
        "caption",
        "success",
        "warning",
        "info",
        "metric",
        "json",
        "text",
        "expander",
    ):
        for block in getattr(app, name):
            chunks.append(str(getattr(block, "value", "")))
            chunks.append(str(getattr(block, "label", "")))
    return "\n".join(chunks)
