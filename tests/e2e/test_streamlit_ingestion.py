"""End-to-end Streamlit UI verification for dataset upload and dataset listing views."""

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
def test_streamlit_datasets_and_upload_pages(db: Session, tmp_path, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    get_settings.cache_clear()
    reset_engine()
    try:
        email = f"ui-ingest-{uuid.uuid4().hex[:8]}@example.com"
        username = f"ui{uuid.uuid4().hex[:8]}"
        user = create_user(
            db,
            email=email,
            username=username,
            full_name="UI Ingestion Analyst",
            password="forest-path-19",
            role=UserRole.DATA_ANALYST,
        )
        ds = upload_dataset(
            db,
            user,
            filename="orders_q4.csv",
            data=b"order_id,product,total\n1,Widget,25.5\n2,Gadget,40.0\n",
            dataset_name="Q4 Orders",
        )

        app = AppTest.from_file("frontend/app.py", default_timeout=60)
        app.run()
        assert not app.exception

        # Sign in
        app.text_input(key="login_email").set_value(email).run()
        app.text_input(key="login_password").set_value("forest-path-19").run()
        sign_in_btn = [b for b in app.button if b.label == "Sign in"][0]
        sign_in_btn.click().run()
        assert not app.exception, app.exception

        # Overview shows 1 accessible dataset and cleaned sidebar navigation
        overview_text = _visible_text(app)
        assert "Accessible datasets" in overview_text, overview_text
        sidebar_options = list(app.sidebar.radio[0].options)
        assert "Upload Dataset" not in sidebar_options
        assert "Modules" not in sidebar_options
        assert "Datasets" in sidebar_options

        # Visit consolidated Datasets page (Browse & Manage + Upload Dataset tabs)
        app.sidebar.radio[0].set_value("Datasets").run()
        assert not app.exception, app.exception
        datasets_text = _visible_text(app)
        assert "Upload Dataset" in datasets_text, datasets_text
        assert "CSV, XLSX, and JSON" in datasets_text, datasets_text
        assert "Q4 Orders" in datasets_text, datasets_text
        assert str(ds.id) in datasets_text, datasets_text
        assert "Registered schema" in datasets_text, datasets_text
        assert "Data preview" in datasets_text, datasets_text
        assert "Showing rows 1–2 of 2." in datasets_text, datasets_text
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
