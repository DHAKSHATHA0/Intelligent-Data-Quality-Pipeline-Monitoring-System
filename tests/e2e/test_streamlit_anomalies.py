"""End-to-end Streamlit UI verification for the Anomaly Detection page."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from backend.core.config import get_settings
from backend.database.models import UserRole
from backend.database.session import reset_engine
from backend.services.anomaly_service import list_anomaly_runs
from backend.services.auth_service import create_user
from backend.services.dataset_service import upload_dataset


@pytest.mark.e2e
def test_streamlit_anomaly_detection_runs_and_displays_findings(db: Session, tmp_path, monkeypatch) -> None:
    pytest.importorskip("streamlit.testing.v1")
    from streamlit.testing.v1 import AppTest

    test_url = get_settings().test_database_url
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("STORAGE_LOCAL_PATH", str(tmp_path))
    get_settings.cache_clear()
    reset_engine()
    try:
        email = f"ui-anom-{uuid.uuid4().hex[:8]}@example.com"
        username = f"uianom{uuid.uuid4().hex[:5]}"
        user = create_user(
            db,
            email=email,
            username=username,
            full_name="UI Anomaly Analyst",
            password="forest-path-19",
            role=UserRole.DATA_ANALYST,
        )
        rows = ["id,x,y"] + [f"{i},{10 + (i % 3)},{20 + (i % 4)}" for i in range(1, 25)] + ["25,5000,9000"]
        ds = upload_dataset(
            db,
            user,
            filename="anom.csv",
            data="\n".join(rows).encode("utf-8"),
            dataset_name="Anomaly Target",
        )

        app = AppTest.from_file("frontend/app.py", default_timeout=60)
        app.run()
        assert not app.exception

        app.text_input(key="login_email").set_value(email).run()
        app.text_input(key="login_password").set_value("forest-path-19").run()
        sign_in_btn = [b for b in app.button if b.label == "Sign in"][0]
        sign_in_btn.click().run()
        assert not app.exception, app.exception

        app.sidebar.radio[0].set_value("Anomaly Detection").run()
        assert not app.exception, app.exception

        run_btn = [b for b in app.button if b.label == "Run anomaly detection"][0]
        run_btn.click().run()
        assert not app.exception, app.exception

        visible = _visible_text(app)
        assert "Anomaly Detection" in visible, visible
        assert "Anomaly Run Status: Completed" in visible, visible
        assert "Anomaly Target" in visible, visible
        assert "(v1)" in visible, visible
        assert "Run ID" in visible, visible
        assert "Findings detected:" in visible, visible
        assert "Methods:" in visible, visible
        assert "Total anomalies" in visible, visible
        assert "Flagged anomalies" in visible, visible

        # Status persists across reruns and navigating away & back
        app.run()
        assert "Anomaly Run Status: Completed" in _visible_text(app)

        app.sidebar.radio[0].set_value("Overview").run()
        assert not app.exception, app.exception
        app.sidebar.radio[0].set_value("Anomaly Detection").run()
        assert not app.exception, app.exception
        revisited = _visible_text(app)
        assert "Anomaly Run Status: Completed" in revisited, revisited
        assert "Anomaly Target" in revisited, revisited

        # Duplicate lock prevents accidental re-execution while inflight
        app.session_state["anomaly_run_inflight"] = True
        app.run()
        disabled_btn = [b for b in app.button if b.label == "Run anomaly detection"][0]
        assert disabled_btn.disabled is True
        assert len(list_anomaly_runs(db, user, ds.id)) == 1
        app.session_state["anomaly_run_inflight"] = False

        # Trigger a failing run (uncheck all detection methods) -> replaces prior Completed banner with Failed
        for prefix in ("anom_z_", "anom_mz_", "anom_iqr_", "anom_if_", "anom_drift_", "anom_ts_"):
            app.checkbox(key=f"{prefix}{ds.id}").uncheck()
        app.run()
        run_btn = [b for b in app.button if b.label == "Run anomaly detection"][0]
        run_btn.click().run()
        assert not app.exception, app.exception
        failed_visible = _visible_text(app)
        assert "Anomaly Run Status: Failed" in failed_visible, failed_visible
        assert "Anomaly Run Status: Completed" not in failed_visible, failed_visible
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
        "info",
        "warning",
        "error",
        "metric",
        "json",
        "text",
    ):
        for block in getattr(app, name):
            chunks.append(str(getattr(block, "value", "")))
            chunks.append(str(getattr(block, "label", "")))
    return "\n".join(chunks)
