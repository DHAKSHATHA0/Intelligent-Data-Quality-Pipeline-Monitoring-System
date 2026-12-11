"""End-to-end Streamlit UI verification for the Pipeline Management page."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from backend.core.config import get_settings
from backend.database.models import UserRole
from backend.database.session import reset_engine
from backend.services.auth_service import create_user
from backend.services.dataset_service import upload_dataset


@pytest.mark.e2e
def test_streamlit_pipelines_create_and_graceful_airflow_status(db: Session, tmp_path, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    monkeypatch.setenv("AIRFLOW_BASE_URL", "http://127.0.0.1:59999")
    get_settings.cache_clear()
    reset_engine()
    try:
        email = f"ui-pipe-{uuid.uuid4().hex[:8]}@example.com"
        username = f"uipipe{uuid.uuid4().hex[:5]}"
        user = create_user(
            db,
            email=email,
            username=username,
            full_name="UI Pipeline Engineer",
            password="forest-path-19",
            role=UserRole.DATA_ENGINEER,
        )
        upload_dataset(
            db,
            user,
            filename="pipe.csv",
            data=b"id,val\n1,10\n2,20\n",
            dataset_name="Pipeline UI Dataset",
        )

        app = AppTest.from_file("frontend/app.py", default_timeout=60)
        app.run()
        assert not app.exception

        app.text_input(key="login_email").set_value(email).run()
        app.text_input(key="login_password").set_value("forest-path-19").run()
        sign_in_btn = [b for b in app.button if b.label == "Sign in"][0]
        sign_in_btn.click().run()
        assert not app.exception, app.exception

        app.sidebar.radio[0].set_value("Pipelines").run()
        assert not app.exception, app.exception

        # Create a pipeline via UI
        app.text_input(key="new_pipe_name").set_value("Nightly Quality Check").run()
        app.text_area(key="new_pipe_desc").set_value("Automated nightly run").run()
        create_btn = [b for b in app.button if b.label == "Create pipeline"][0]
        create_btn.click().run()
        assert not app.exception, app.exception

        visible = _visible_text(app)
        assert "Pipeline Management" in visible, visible
        assert "Nightly Quality Check" in visible, visible
        assert "Apache Airflow is currently unavailable" in visible, visible
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        reset_engine()


def _visible_text(app) -> str:
    chunks: list[str] = []
    for name in ("title", "header", "subheader", "markdown", "caption", "success", "warning", "info", "metric", "json", "text"):
        for block in getattr(app, name):
            chunks.append(str(getattr(block, "value", "")))
            chunks.append(str(getattr(block, "label", "")))
    return "\n".join(chunks)

