"""Unit tests for Anomaly Detection persistent status logic and cleaned UI modules."""

from __future__ import annotations

import importlib
import uuid
from datetime import datetime, timezone

import pytest

from backend.database.models import RunStatus
from backend.ml.anomaly_detector import AnomalyDetectionConfig
from backend.services.anomaly_service import AnomalyRunSummary
from frontend.ui import anomaly_view


def _make_run(
    dataset_id: uuid.UUID,
    *,
    status: RunStatus,
    anomaly_count: int = 0,
    selected_methods: list[str] | None = None,
    error_message: str | None = None,
) -> AnomalyRunSummary:
    now = datetime.now(timezone.utc)
    summary_json: dict[str, object] = {}
    if selected_methods is not None:
        summary_json["selected_methods"] = selected_methods
    if error_message is not None:
        summary_json["error_message"] = error_message
    return AnomalyRunSummary(
        id=uuid.uuid4(),
        dataset_id=dataset_id,
        version_id=uuid.uuid4(),
        version_number=2,
        pipeline_run_id=None,
        status=status,
        anomaly_count=anomaly_count,
        config_json={"enable_zscore": True, "enable_iqr": True},
        summary_json=summary_json,
        started_at=now,
        finished_at=None if status in {RunStatus.PENDING, RunStatus.RUNNING} else now,
        created_at=now,
    )


def test_resolve_status_banner_prioritizes_active_db_queued_and_running(monkeypatch) -> None:
    ds_id = uuid.uuid4()
    fake_state: dict[str, object] = {
        "anomaly_run_feedback_by_dataset": {
            str(ds_id): {"status": "completed", "run_id": "old", "dataset_name": "Orders"}
        }
    }
    monkeypatch.setattr(anomaly_view.st, "session_state", fake_state)

    queued = _make_run(ds_id, status=RunStatus.PENDING, selected_methods=["Z-score"])
    banner = anomaly_view._resolve_status_banner(dataset_id=ds_id, dataset_name="Orders", runs=[queued])
    assert banner is not None
    assert banner["status"] == "queued"
    assert banner["run_id"] == str(queued.id)
    assert banner["selected_methods"] == ["Z-score"]

    running = _make_run(ds_id, status=RunStatus.RUNNING, selected_methods=["IQR outliers"])
    banner = anomaly_view._resolve_status_banner(dataset_id=ds_id, dataset_name="Orders", runs=[running])
    assert banner is not None
    assert banner["status"] == "running"
    assert banner["selected_methods"] == ["IQR outliers"]


def test_resolve_status_banner_uses_session_and_falls_back_to_db_history(monkeypatch) -> None:
    ds_id = uuid.uuid4()
    fake_state: dict[str, object] = {}
    monkeypatch.setattr(anomaly_view.st, "session_state", fake_state)

    # Empty runs and empty session -> None
    assert anomaly_view._resolve_status_banner(dataset_id=ds_id, dataset_name="Orders", runs=[]) is None

    # DB failed run fallback includes sanitized error message
    failed = _make_run(
        ds_id,
        status=RunStatus.FAILED,
        selected_methods=["Z-score"],
        error_message="Missing stored blob",
    )
    banner = anomaly_view._resolve_status_banner(dataset_id=ds_id, dataset_name="Orders", runs=[failed])
    assert banner is not None
    assert banner["status"] == "failed"
    assert banner["error_message"] == "Missing stored blob"

    # Session state overrides historical DB state for the active dataset
    fake_state["anomaly_run_feedback_by_dataset"] = {
        str(ds_id): {
            "status": "completed",
            "run_id": "sess-run",
            "dataset_name": "Orders",
            "version_number": 3,
            "anomaly_count": 4,
            "selected_methods": ["Isolation Forest (ML)"],
        }
    }
    succeeded = _make_run(ds_id, status=RunStatus.SUCCEEDED, anomaly_count=2)
    banner = anomaly_view._resolve_status_banner(dataset_id=ds_id, dataset_name="Orders", runs=[succeeded])
    assert banner is not None
    assert banner["run_id"] == "sess-run"
    assert banner["anomaly_count"] == 4


def test_render_status_banner_displays_all_states_and_redacts_secrets(monkeypatch) -> None:
    captured: list[tuple[str, str]] = []
    monkeypatch.setattr(anomaly_view.st, "info", lambda msg: captured.append(("info", msg)))
    monkeypatch.setattr(anomaly_view.st, "success", lambda msg: captured.append(("success", msg)))
    monkeypatch.setattr(anomaly_view.st, "error", lambda msg: captured.append(("error", msg)))

    base = {
        "dataset_name": "Orders",
        "version_number": 2,
        "run_id": "11111111-2222-3333-4444-555555555555",
        "completed_at": "2026-12-01T10:00:00+00:00",
        "anomaly_count": 7,
        "selected_methods": ["Z-score", "IQR outliers"],
    }
    anomaly_view._render_status_banner({**base, "status": "queued"})
    anomaly_view._render_status_banner({**base, "status": "running"})
    anomaly_view._render_status_banner({**base, "status": "completed"})
    anomaly_view._render_status_banner(
        {**base, "status": "failed", "error_message": "token=sk-1234567890abcdef failed"}
    )

    assert ("info", captured[0][1]) == captured[0] and "Anomaly Run Status: Queued" in captured[0][1]
    assert "Anomaly Run Status: Running" in captured[1][1]
    assert captured[2][0] == "success"
    assert "Anomaly Run Status: Completed" in captured[2][1]
    assert "Orders` (v2)" in captured[2][1]
    assert "Findings detected: **7**" in captured[2][1]
    assert "Z-score, IQR outliers" in captured[2][1]
    assert captured[3][0] == "error"
    assert "Anomaly Run Status: Failed" in captured[3][1]
    assert "sk-1234567890abcdef" not in captured[3][1]


def test_selected_methods_helper_and_frontend_navigation_imports() -> None:
    cfg = AnomalyDetectionConfig(
        enable_zscore=True,
        enable_modified_zscore=False,
        enable_iqr=True,
        enable_isolation_forest=False,
        enable_drift=True,
        enable_time_series=False,
    )
    assert anomaly_view._selected_methods_from_config(cfg) == [
        "Z-score",
        "IQR outliers",
        "Volume & schema drift",
    ]

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("frontend.ui.upload_view")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("frontend.ui.modules_view")

    app_mod = importlib.import_module("frontend.app")
    assert hasattr(app_mod, "main")
