"""End-to-end Streamlit UI verification for the Data Quality page."""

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
def test_streamlit_data_quality_rules_validation_and_report(db: Session, tmp_path, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    get_settings.cache_clear()
    reset_engine()
    try:
        email = f"ui-dq-{uuid.uuid4().hex[:8]}@example.com"
        username = f"uidq{uuid.uuid4().hex[:6]}"
        user = create_user(
            db,
            email=email,
            username=username,
            full_name="UI Quality Analyst",
            password="forest-path-19",
            role=UserRole.DATA_ANALYST,
        )
        upload_dataset(
            db,
            user,
            filename="orders_dq.csv",
            data=b"order_id,email,price\n1,alice@example.com,20.0\n1,bad-email,-5.0\n",
            dataset_name="Orders Quality Target",
        )

        app = AppTest.from_file("frontend/app.py", default_timeout=60)
        app.run()
        assert not app.exception

        app.text_input(key="login_email").set_value(email).run()
        app.text_input(key="login_password").set_value("forest-path-19").run()
        sign_in_btn = [b for b in app.button if b.label == "Sign in"][0]
        sign_in_btn.click().run()
        assert not app.exception, app.exception

        app.sidebar.radio[0].set_value("Data Quality").run()
        assert not app.exception, app.exception
        assert "Data Quality" in _visible_text(app)

        # Generate starter rules
        starter_btn = [b for b in app.button if b.label == "Generate starter rules from schema"][0]
        starter_btn.click().run()
        assert not app.exception, app.exception

        # Run validation
        run_btn = [b for b in app.button if b.label == "Run validation"][0]
        run_btn.click().run()
        assert not app.exception, app.exception

        visible = _visible_text(app)
        assert "Quality score" in visible, visible
        assert "Critical failure present" in visible, visible
        assert "Rule results" in visible, visible
        assert "Failed-row samples" in visible, visible
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        reset_engine()


def _visible_text(app) -> str:
    chunks: list[str] = []
    for name in ("title", "header", "subheader", "markdown", "caption", "success", "error", "info", "metric", "json", "text"):
        for block in getattr(app, name):
            chunks.append(str(getattr(block, "value", "")))
            chunks.append(str(getattr(block, "label", "")))
    return "\n".join(chunks)
