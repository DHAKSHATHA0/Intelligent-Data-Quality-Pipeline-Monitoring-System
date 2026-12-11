"""End-to-end Streamlit UI verification for the Business Analytics page."""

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
def test_streamlit_business_analytics_eda_kpi_and_sql(db: Session, tmp_path, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    get_settings.cache_clear()
    reset_engine()
    try:
        email = f"ui-ana-{uuid.uuid4().hex[:8]}@example.com"
        username = f"uiana{uuid.uuid4().hex[:6]}"
        user = create_user(
            db,
            email=email,
            username=username,
            full_name="UI Analytics User",
            password="forest-path-19",
            role=UserRole.DATA_ANALYST,
        )
        ds = upload_dataset(
            db,
            user,
            filename="biz.csv",
            data=b"order_id,category,revenue,order_date\n1,Tech,120.0,2026-01-10\n2,Office,80.0,2026-02-15\n",
            dataset_name="Biz Analytics",
        )

        app = AppTest.from_file("frontend/app.py", default_timeout=60)
        app.run()
        assert not app.exception

        app.text_input(key="login_email").set_value(email).run()
        app.text_input(key="login_password").set_value("forest-path-19").run()
        sign_in_btn = [b for b in app.button if b.label == "Sign in"][0]
        sign_in_btn.click().run()
        assert not app.exception, app.exception

        app.sidebar.radio[0].set_value("Business Analytics").run()
        assert not app.exception, app.exception

        # Map Revenue column and compute KPI run
        app.selectbox(key=f"kpi_rev_{ds.id}").set_value("revenue").run()
        kpi_btn = [b for b in app.button if b.label == "Calculate & save KPI run"][0]
        kpi_btn.click().run()
        assert not app.exception, app.exception

        # Execute preset SQL query
        sql_btn = [b for b in app.button if b.label == "Execute read-only SQL"][0]
        sql_btn.click().run()
        assert not app.exception, app.exception

        visible = _visible_text(app)
        assert "Business Analytics & EDA" in visible, visible
        assert "Total revenue" in visible, visible
        assert "Returned 2 row(s)" in visible, visible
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
