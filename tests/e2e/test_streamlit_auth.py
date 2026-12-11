"""The Streamlit shell can register an account and show live database status."""

from __future__ import annotations

import uuid

import pytest

from backend.core.config import get_settings
from backend.database.session import reset_engine


@pytest.mark.e2e
def test_register_then_overview_shows_the_test_database(migrated_engine, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    get_settings.cache_clear()
    reset_engine()

    email = f"pytest-e2e-{uuid.uuid4().hex[:8]}@example.com"
    username = f"e2e{uuid.uuid4().hex[:8]}"
    app = AppTest.from_file("frontend/app.py", default_timeout=60)
    app.run()
    assert not app.exception

    app.radio[0].set_value("Create account").run()
    app.text_input(key="reg_name").set_value("E2E Analyst").run()
    app.text_input(key="reg_username").set_value(username).run()
    app.text_input(key="reg_email").set_value(email).run()
    app.text_input(key="reg_password").set_value("forest-path-19").run()
    app.button[0].click().run()

    assert not app.exception, app.exception
    visible = _visible_text(app)
    assert "Overview" in visible, visible
    assert "Database" in visible and "Connected" in visible, visible
    assert "idq_test" in visible, visible
    assert "PostgreSQL and pgvector are ready" in visible, visible


def _visible_text(app) -> str:
    chunks: list[str] = []
    for name in ("title", "header", "subheader", "markdown", "caption", "success", "metric", "json", "text"):
        for block in getattr(app, name):
            chunks.append(str(getattr(block, "value", "")))
            chunks.append(str(getattr(block, "label", "")))
    return "\n".join(chunks)
