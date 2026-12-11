"""End-to-end Streamlit UI verification for the Data Cleaning page."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from backend.core.config import get_settings
from backend.database.models import UserRole
from backend.database.session import reset_engine
from backend.services.auth_service import create_user
from backend.services.dataset_service import get_dataset, upload_dataset


@pytest.mark.e2e
def test_streamlit_data_cleaning_preview_approval_and_version_creation(db: Session, tmp_path, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    get_settings.cache_clear()
    reset_engine()
    try:
        email = f"ui-clean-{uuid.uuid4().hex[:8]}@example.com"
        username = f"uiclean{uuid.uuid4().hex[:5]}"
        user = create_user(
            db,
            email=email,
            username=username,
            full_name="UI Cleaning Analyst",
            password="forest-path-19",
            role=UserRole.DATA_ANALYST,
        )
        ds = upload_dataset(
            db,
            user,
            filename="dirty_orders.csv",
            data=b"id,city\n1,  boston \n1,  boston \n2,austin\n",
            dataset_name="Dirty Orders",
        )

        app = AppTest.from_file("frontend/app.py", default_timeout=60)
        app.run()
        assert not app.exception

        app.text_input(key="login_email").set_value(email).run()
        app.text_input(key="login_password").set_value("forest-path-19").run()
        sign_in_btn = [b for b in app.button if b.label == "Sign in"][0]
        sign_in_btn.click().run()
        assert not app.exception, app.exception

        app.sidebar.radio[0].set_value("Data Cleaning").run()
        assert not app.exception, app.exception

        # Configure remove_duplicates step
        app.selectbox(key=f"clean_op_type_{ds.id}").set_value("remove_duplicates").run()
        add_btn = [b for b in app.button if b.label == "Add step to pipeline"][0]
        add_btn.click().run()
        assert not app.exception, app.exception

        # Preview changes
        preview_btn = [b for b in app.button if b.label == "Preview changes"][0]
        preview_btn.click().run()
        assert not app.exception, app.exception
        assert "Before vs after preview" in _visible_text(app)

        # Approve and apply cleaning
        app.checkbox(key=f"clean_confirm_{ds.id}").set_value(True).run()
        apply_btn = [b for b in app.button if b.label == "Apply & create cleaned version"][0]
        apply_btn.click().run()
        assert not app.exception, app.exception

        visible = _visible_text(app)
        assert "Created cleaned version v2" in visible, visible

        versions = get_dataset(db, user, ds.id).versions
        assert len(versions) == 2
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        reset_engine()


def _visible_text(app) -> str:
    chunks: list[str] = []
    for name in ("title", "header", "subheader", "markdown", "caption", "success", "info", "metric", "json", "text"):
        for block in getattr(app, name):
            chunks.append(str(getattr(block, "value", "")))
            chunks.append(str(getattr(block, "label", "")))
    return "\n".join(chunks)
