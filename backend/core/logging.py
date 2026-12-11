"""Structured JSON logging formatted for local console and AWS CloudWatch ingestion."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone

_OPENAI_KEY_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
_AWS_ACCESS_KEY_RE = re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}")
_DSN_CRED_RE = re.compile(r"(postgresql(?:\+\w+)?://[^:\s/]+:)([^@\s/]+)(@)")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._-]+", re.IGNORECASE)


def redact_log_message(message: str) -> str:
    """Scrub API keys, AWS key IDs, Bearer tokens, and database passwords from logs."""
    if not message:
        return ""
    cleaned = _OPENAI_KEY_RE.sub("[REDACTED]", message)
    cleaned = _AWS_ACCESS_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = _DSN_CRED_RE.sub(r"\1[REDACTED]\3", cleaned)
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, str] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": os.getenv("SERVICE_NAME", "idq-app"),
            "environment": os.getenv("APP_ENV", "development"),
            "logger": record.name,
            "message": redact_log_message(record.getMessage()),
        }
        if record.exc_info and record.exc_info[0] is not None:
            payload["error_type"] = record.exc_info[0].__name__
        return json.dumps(payload)


def configure_logging(level: str) -> None:
    root = logging.getLogger()
    if getattr(root, "_idq_configured", False):
        root.setLevel(level.upper())
        return
    root.setLevel(level.upper())
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root.handlers = [handler]
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("boto3").setLevel(logging.WARNING)
    setattr(root, "_idq_configured", True)
