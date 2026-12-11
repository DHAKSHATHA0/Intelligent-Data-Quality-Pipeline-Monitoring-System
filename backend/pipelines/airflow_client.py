"""Airflow Stable REST API v1 client. Credentials are never exposed to callers."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import requests

from backend.core.config import Settings, get_settings
from backend.services.errors import PipelineError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AirflowHealth:
    available: bool
    scheduler_status: str | None
    metadatabase_status: str | None
    message: str


class AirflowClient:
    """Thin HTTP client for Apache Airflow REST API `/api/v1`."""

    def __init__(self, settings: Settings | None = None) -> None:
        cfg = settings or get_settings()
        self.base_url = cfg.airflow_base_url.rstrip("/")
        self.timeout = cfg.airflow_request_timeout_seconds
        self._auth = (cfg.airflow_username, cfg.airflow_password)

    def health(self) -> AirflowHealth:
        """Check Airflow webserver, metadatabase, and scheduler availability."""
        try:
            resp = requests.get(f"{self.base_url}/api/v1/health", timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json()
            sched = (payload.get("scheduler") or {}).get("status")
            meta = (payload.get("metadatabase") or {}).get("status")
            healthy = meta == "healthy" and sched == "healthy"
            return AirflowHealth(
                available=True,
                scheduler_status=sched,
                metadatabase_status=meta,
                message="Airflow is healthy." if healthy else f"Airflow reachable (scheduler={sched}, db={meta}).",
            )
        except requests.RequestException as exc:
            logger.warning("airflow_health_unavailable error_type=%s", type(exc).__name__)
            return AirflowHealth(
                available=False,
                scheduler_status=None,
                metadatabase_status=None,
                message="Apache Airflow is currently unavailable.",
            )

    def trigger_dag(self, dag_id: str, dag_run_id: str, conf: dict[str, Any]) -> dict[str, Any]:
        """Unpause DAG if needed and trigger a new DAG run with compact `conf`."""
        self.set_dag_paused(dag_id, paused=False)
        try:
            resp = requests.post(
                f"{self.base_url}/api/v1/dags/{dag_id}/dagRuns",
                auth=self._auth,
                json={"dag_run_id": dag_run_id, "conf": conf},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.error("airflow_trigger_failed dag_id=%s error_type=%s", dag_id, type(exc).__name__)
            raise PipelineError("Apache Airflow is unavailable; could not trigger DAG run.", "airflow_unavailable") from exc

        if resp.status_code >= 400:
            logger.error("airflow_trigger_rejected dag_id=%s status=%s", dag_id, resp.status_code)
            raise PipelineError(
                f"Airflow rejected DAG trigger (HTTP {resp.status_code}).",
                "airflow_api_error",
            )
        return dict(resp.json())

    def set_dag_paused(self, dag_id: str, *, paused: bool) -> None:
        """Pause or unpause an Airflow DAG."""
        try:
            resp = requests.patch(
                f"{self.base_url}/api/v1/dags/{dag_id}",
                auth=self._auth,
                json={"is_paused": paused},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.warning("airflow_patch_dag_failed dag_id=%s error_type=%s", dag_id, type(exc).__name__)
            raise PipelineError("Apache Airflow is unavailable.", "airflow_unavailable") from exc

        if resp.status_code >= 400:
            raise PipelineError(
                f"Airflow could not update DAG '{dag_id}' (HTTP {resp.status_code}).",
                "airflow_api_error",
            )

    def get_dag_run(self, dag_id: str, dag_run_id: str) -> dict[str, Any]:
        """Retrieve Airflow DAG run status."""
        try:
            resp = requests.get(
                f"{self.base_url}/api/v1/dags/{dag_id}/dagRuns/{dag_run_id}",
                auth=self._auth,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise PipelineError("Apache Airflow is unavailable.", "airflow_unavailable") from exc
        if resp.status_code >= 400:
            raise PipelineError(f"Could not fetch DAG run from Airflow (HTTP {resp.status_code}).", "airflow_api_error")
        return dict(resp.json())

    def list_task_instances(self, dag_id: str, dag_run_id: str) -> list[dict[str, Any]]:
        """List Airflow task instances for a DAG run."""
        try:
            resp = requests.get(
                f"{self.base_url}/api/v1/dags/{dag_id}/dagRuns/{dag_run_id}/taskInstances",
                auth=self._auth,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise PipelineError("Apache Airflow is unavailable.", "airflow_unavailable") from exc
        if resp.status_code >= 400:
            raise PipelineError(f"Could not list task instances (HTTP {resp.status_code}).", "airflow_api_error")
        return list((resp.json() or {}).get("task_instances", []))

    def get_task_log(self, dag_id: str, dag_run_id: str, task_id: str, try_number: int = 1) -> str:
        """Fetch task log text from Airflow REST API."""
        try:
            resp = requests.get(
                f"{self.base_url}/api/v1/dags/{dag_id}/dagRuns/{dag_run_id}/taskInstances/{task_id}/logs/{try_number}",
                auth=self._auth,
                headers={"Accept": "text/plain"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise PipelineError("Apache Airflow is unavailable.", "airflow_unavailable") from exc
        if resp.status_code >= 400:
            raise PipelineError(f"Could not fetch task log (HTTP {resp.status_code}).", "airflow_api_error")
        return resp.text

