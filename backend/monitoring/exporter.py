"""HTTP exporter serving /metrics, /health (liveness), and /ready (readiness)."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import threading
from collections.abc import Callable, Iterable
from socketserver import ThreadingMixIn
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from prometheus_client import CollectorRegistry, make_wsgi_app

from backend.core.config import get_settings
from backend.core.logging import configure_logging
from backend.database.session import dispose_engine, session_scope
from backend.ingestion.storage import get_storage
from backend.monitoring.collector import IdqMetricsCollector, build_metrics_registry
from backend.services.health_service import database_status

logger = logging.getLogger(__name__)


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class _QuietRequestHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.debug("exporter_http %s", format % args)


def check_readiness() -> tuple[bool, dict[str, Any]]:
    """Verify database connectivity, expected schema tables, and storage backend config."""
    settings = get_settings()
    try:
        settings.validate_for_runtime()
    except Exception as exc:
        logger.warning("readiness_config_invalid error_type=%s", type(exc).__name__)
        return False, {"status": "not_ready", "reason": "configuration_invalid"}

    try:
        with session_scope() as session:
            db_state = database_status(session)
    except Exception as exc:
        logger.warning("readiness_db_unavailable error_type=%s", type(exc).__name__)
        return False, {"status": "not_ready", "database": "unavailable"}

    if not db_state.connected or db_state.missing_tables:
        return False, {
            "status": "not_ready",
            "database": "connected" if db_state.connected else "unavailable",
            "missing_tables": list(db_state.missing_tables),
        }

    try:
        get_storage(settings)
    except Exception as exc:
        logger.warning("readiness_storage_unavailable error_type=%s", type(exc).__name__)
        return False, {
            "status": "not_ready",
            "database": "connected",
            "storage_backend": settings.storage_backend,
            "storage": "unavailable",
        }

    return True, {
        "status": "ready",
        "database": "connected",
        "pgvector": db_state.pgvector_version or "missing",
        "table_count": len(db_state.tables),
        "storage_backend": settings.storage_backend,
    }


def create_exporter_app(
    registry: CollectorRegistry | None = None,
    *,
    readiness_checker: Callable[[], tuple[bool, dict[str, Any]]] | None = None,
) -> Callable[[dict[str, Any], Callable[..., Any]], Iterable[bytes]]:
    """Build a WSGI application serving /metrics (Prometheus), /health, and /ready."""
    active_registry = registry or build_metrics_registry()
    metrics_app = make_wsgi_app(active_registry)
    active_readiness = readiness_checker or check_readiness

    def _app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        path = environ.get("PATH_INFO", "/")
        method = environ.get("REQUEST_METHOD", "GET").upper()

        if path == "/health" and method in {"GET", "HEAD"}:
            body = json.dumps({"status": "ok", "service": "idq-metrics-exporter"}).encode("utf-8")
            start_response(
                "200 OK",
                [
                    ("Content-Type", "application/json; charset=utf-8"),
                    ("Content-Length", str(len(body))),
                ],
            )
            return [b"" if method == "HEAD" else body]

        if path == "/ready" and method in {"GET", "HEAD"}:
            ready, payload = active_readiness()
            status_line = "200 OK" if ready else "503 Service Unavailable"
            body = json.dumps(payload).encode("utf-8")
            start_response(
                status_line,
                [
                    ("Content-Type", "application/json; charset=utf-8"),
                    ("Content-Length", str(len(body))),
                ],
            )
            return [b"" if method == "HEAD" else body]

        if path == "/metrics" and method in {"GET", "HEAD"}:
            return metrics_app(environ, start_response)

        err = json.dumps({"error": "not_found"}).encode("utf-8")
        start_response(
            "404 Not Found",
            [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Content-Length", str(len(err))),
            ],
        )
        return [b"" if method == "HEAD" else err]

    return _app


def start_exporter_server(
    *,
    host: str | None = None,
    port: int | None = None,
    registry: CollectorRegistry | None = None,
    readiness_checker: Callable[[], tuple[bool, dict[str, Any]]] | None = None,
) -> tuple[WSGIServer, threading.Thread]:
    """Start the exporter WSGI server in a background thread and return `(server, thread)`."""
    settings = get_settings()
    bind_host = host if host is not None else settings.metrics_exporter_host
    bind_port = int(port if port is not None else settings.metrics_exporter_port)
    app = create_exporter_app(registry, readiness_checker=readiness_checker)
    server = make_server(
        bind_host,
        bind_port,
        app,
        server_class=_ThreadingWSGIServer,
        handler_class=_QuietRequestHandler,
    )
    thread = threading.Thread(target=server.serve_forever, name="idq-metrics-exporter", daemon=True)
    thread.start()
    return server, thread


def run_exporter(
    *,
    host: str | None = None,
    port: int | None = None,
    collector: IdqMetricsCollector | None = None,
) -> int:
    """Blocking entrypoint for `python -m backend.monitoring.exporter` with graceful signal handling."""
    settings = get_settings()
    settings.validate_for_runtime()
    configure_logging(settings.log_level)

    registry = build_metrics_registry(collector=collector)
    server, thread = start_exporter_server(host=host, port=port, registry=registry)
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("metrics_exporter_stopping signal=%s", signum)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except ValueError:
            pass

    logger.info(
        "metrics_exporter_listening host=%s port=%s",
        server.server_address[0],
        server.server_address[1],
    )
    try:
        while not stop_event.wait(timeout=0.5):
            if not thread.is_alive():
                break
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
        dispose_engine()
        logger.info("metrics_exporter_stopped")
    return 0


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Run the IDQ Prometheus metrics HTTP exporter.")
    parser.add_argument("--host", default=None, help="Bind host (default from METRICS_EXPORTER_HOST).")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default from METRICS_EXPORTER_PORT).")
    args = parser.parse_args()
    return run_exporter(host=args.host, port=args.port)


if __name__ == "__main__":
    raise SystemExit(_cli())
