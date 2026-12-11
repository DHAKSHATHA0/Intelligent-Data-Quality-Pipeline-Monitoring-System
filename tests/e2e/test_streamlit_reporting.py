"""End-to-end Streamlit UI verification for Phase 11 Reporting & Export Management."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from backend.core.config import get_settings
from backend.database.models import UserRole
from backend.database.session import reset_engine
from backend.services.auth_service import create_user
from backend.services.dataset_service import upload_dataset
from backend.services.profiling_service import run_profiling
from backend.services.quality_service import generate_starter_rules, run_validation


@pytest.mark.e2e
def test_streamlit_reporting_generate_preview_export_history_and_isolation(db: Session, tmp_path, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    get_settings.cache_clear()
    reset_engine()
    try:
        email = f"ui-rep-{uuid.uuid4().hex[:8]}@example.com"
        username = f"uirep{uuid.uuid4().hex[:6]}"
        user = create_user(
            db,
            email=email,
            username=username,
            full_name="UI Reporting Analyst",
            password="forest-path-19",
            role=UserRole.DATA_ANALYST,
        )
        ds = upload_dataset(
            db,
            user,
            filename="reporting_ui.csv",
            data=b"id,revenue,category\n1,120.5,Tech\n2,80.0,Office\n",
            dataset_name="Reporting UI Dataset",
        )
        run_profiling(db, user, ds.id)
        generate_starter_rules(db, user, ds.id)
        run_validation(db, user, ds.id)

        app = AppTest.from_file("frontend/app.py", default_timeout=60)
        app.run()
        assert not app.exception

        app.text_input(key="login_email").set_value(email).run()
        app.text_input(key="login_password").set_value("forest-path-19").run()
        [b for b in app.button if b.label == "Sign in"][0].click().run()
        assert not app.exception, app.exception

        app.sidebar.radio[0].set_value("Reporting").run()
        assert not app.exception, app.exception

        # Generate a Comprehensive Dataset Report (PDF + CSV downloads available)
        app.selectbox(key="rep_type_select").set_value("Comprehensive Dataset Report").run()
        app.selectbox(key="rep_format_select").set_value("PDF").run()
        [b for b in app.button if b.label == "Generate report"][0].click().run()
        assert not app.exception, app.exception

        after_gen = _visible_text(app)
        assert "Report generated:" in after_gen
        assert "Report Preview" in after_gen
        assert "Dataset Profiling" in after_gen
        assert "Data Quality Validation" in after_gen
        assert "No cleaning runs have been executed" in after_gen
        assert len(app.get("download_button")) >= 2

        # Verify Report History tab has the saved report and allows deletion with confirmation
        assert "Reporting UI Dataset" in after_gen
        assert "No generated reports yet" not in after_gen

        # Generate a CSV Data Quality Report as well
        app.selectbox(key="rep_type_select").set_value("Data Quality Report").run()
        app.selectbox(key="rep_format_select").set_value("CSV").run()
        [b for b in app.button if b.label == "Generate report"][0].click().run()
        assert not app.exception, app.exception
        after_csv = _visible_text(app)
        assert "Data Quality Report" in after_csv
        assert "Quality Dimension Scores" in after_csv

        # Delete the currently selected report using explicit confirmation checkbox
        rep_id = app.session_state["reporting_selected_id"]
        app.checkbox(key=f"rep_del_confirm_{rep_id}").check().run()
        [b for b in app.button if b.label == "Delete report"][0].click().run()
        assert not app.exception, app.exception

        # Another user cannot see user 1's report or unauthorized dataset
        other_email = f"ui-rep-other-{uuid.uuid4().hex[:8]}@example.com"
        create_user(
            db,
            email=other_email,
            username=f"uirepo{uuid.uuid4().hex[:5]}",
            full_name="Unauthorized Peer",
            password="forest-path-19",
            role=UserRole.DATA_ENGINEER,
        )
        other_app = AppTest.from_file("frontend/app.py", default_timeout=60)
        other_app.run()
        other_app.text_input(key="login_email").set_value(other_email).run()
        other_app.text_input(key="login_password").set_value("forest-path-19").run()
        [b for b in other_app.button if b.label == "Sign in"][0].click().run()
        other_app.sidebar.radio[0].set_value("Reporting").run()
        assert not other_app.exception, other_app.exception

        other_visible = _visible_text(other_app)
        assert "No accessible datasets found" in other_visible
        assert "No generated reports yet" in other_visible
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
