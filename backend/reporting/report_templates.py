"""Report domain models, template metadata, and secret sanitization helpers."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from backend.core.config import get_settings
from backend.database.models import ReportFormat, ReportStatus, ReportType

_OPENAI_KEY_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
_DSN_CRED_RE = re.compile(r"(postgresql(?:\+\w+)?://[^:\s/]+:)([^@\s/]+)(@)")


@dataclass(frozen=True)
class ReportTemplate:
    """Descriptor for a supported Phase 11 report category."""

    report_type: ReportType
    display_name: str
    description: str
    requires_dataset: bool


REPORT_TEMPLATES: dict[ReportType, ReportTemplate] = {
    ReportType.DATASET_PROFILING: ReportTemplate(
        report_type=ReportType.DATASET_PROFILING,
        display_name="Dataset Profiling Report",
        description="Schema, missingness, duplicates, numeric distributions, categorical summaries, and detected patterns.",
        requires_dataset=True,
    ),
    ReportType.DATA_QUALITY: ReportTemplate(
        report_type=ReportType.DATA_QUALITY,
        display_name="Data Quality Report",
        description="Validation run status, quality score, pass/fail rule counts, critical issues, and column findings.",
        requires_dataset=True,
    ),
    ReportType.DATA_CLEANING: ReportTemplate(
        report_type=ReportType.DATA_CLEANING,
        display_name="Data Cleaning Report",
        description="Cleaning operations, affected columns and rows, missing/duplicate handling, and before-and-after impact.",
        requires_dataset=True,
    ),
    ReportType.BUSINESS_ANALYTICS: ReportTemplate(
        report_type=ReportType.BUSINESS_ANALYTICS,
        display_name="Business Analytics Report",
        description="Descriptive EDA statistics, calculated KPIs, breakdowns, trends, and observed analytical limitations.",
        requires_dataset=True,
    ),
    ReportType.ANOMALY_DETECTION: ReportTemplate(
        report_type=ReportType.ANOMALY_DETECTION,
        display_name="Anomaly Detection Report",
        description="Detection run metadata, methods, severity distribution, affected columns, and anomaly samples.",
        requires_dataset=True,
    ),
    ReportType.PIPELINE_EXECUTION: ReportTemplate(
        report_type=ReportType.PIPELINE_EXECUTION,
        display_name="Pipeline Execution Report",
        description="Orchestration run status, duration, task execution table, retries, failed tasks, and error summaries.",
        requires_dataset=False,
    ),
    ReportType.COMPREHENSIVE_DATASET: ReportTemplate(
        report_type=ReportType.COMPREHENSIVE_DATASET,
        display_name="Comprehensive Dataset Report",
        description="Unified multi-stage dataset report combining profiling, validation, cleaning, analytics, anomalies, and pipelines.",
        requires_dataset=True,
    ),
}


@dataclass(frozen=True)
class ReportTable:
    """Bounded tabular dataset included inside a report section."""

    title: str
    columns: tuple[str, ...]
    rows: tuple[dict[str, Any], ...]
    truncated: bool = False
    total_rows: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "columns": list(self.columns),
            "rows": [dict(r) for r in self.rows],
            "truncated": self.truncated,
            "total_rows": self.total_rows if self.total_rows is not None else len(self.rows),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ReportTable:
        cols = tuple(str(c) for c in (payload.get("columns") or ()))
        rows = tuple(dict(r) for r in (payload.get("rows") or ()) if isinstance(r, dict))
        return cls(
            title=str(payload.get("title") or "Table"),
            columns=cols,
            rows=rows,
            truncated=bool(payload.get("truncated", False)),
            total_rows=payload.get("total_rows"),
        )


@dataclass(frozen=True)
class ReportSection:
    """Logical section inside a built report."""

    key: str
    title: str
    available: bool
    summary: str
    metrics: tuple[tuple[str, str], ...] = ()
    tables: tuple[ReportTable, ...] = ()
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "available": self.available,
            "summary": self.summary,
            "metrics": [[k, v] for k, v in self.metrics],
            "tables": [t.to_dict() for t in self.tables],
            "notes": list(self.notes),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ReportSection:
        raw_metrics = payload.get("metrics") or ()
        metrics = tuple(
            (str(pair[0]), str(pair[1]))
            for pair in raw_metrics
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        )
        tables = tuple(
            ReportTable.from_dict(t) for t in (payload.get("tables") or ()) if isinstance(t, dict)
        )
        notes = tuple(str(n) for n in (payload.get("notes") or ()))
        return cls(
            key=str(payload.get("key") or "section"),
            title=str(payload.get("title") or "Section"),
            available=bool(payload.get("available", False)),
            summary=str(payload.get("summary") or ""),
            metrics=metrics,
            tables=tables,
            notes=notes,
        )


@dataclass(frozen=True)
class BuiltReport:
    """Complete structured report generated from verified database records."""

    report_id: uuid.UUID
    report_type: ReportType
    title: str
    dataset_id: uuid.UUID | None
    dataset_name: str | None
    generated_at: datetime
    generated_by: str
    generated_by_id: uuid.UUID
    status: ReportStatus
    export_format: ReportFormat
    source_record_ids: dict[str, Any] = field(default_factory=dict)
    sections: tuple[ReportSection, ...] = ()
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return sanitize_payload(
            {
                "report_id": str(self.report_id),
                "report_type": self.report_type.value,
                "title": self.title,
                "dataset_id": str(self.dataset_id) if self.dataset_id else None,
                "dataset_name": self.dataset_name,
                "generated_at": self.generated_at.isoformat(),
                "generated_by": self.generated_by,
                "generated_by_id": str(self.generated_by_id),
                "status": self.status.value,
                "export_format": self.export_format.value,
                "source_record_ids": dict(self.source_record_ids),
                "sections": [s.to_dict() for s in self.sections],
                "limitations": list(self.limitations),
            }
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> BuiltReport:
        gen_raw = str(payload.get("generated_at") or "")
        gen_dt = datetime.fromisoformat(gen_raw.replace("Z", "+00:00"))
        ds_raw = payload.get("dataset_id")
        return cls(
            report_id=uuid.UUID(str(payload["report_id"])),
            report_type=ReportType(str(payload["report_type"])),
            title=str(payload["title"]),
            dataset_id=uuid.UUID(str(ds_raw)) if ds_raw else None,
            dataset_name=str(payload["dataset_name"]) if payload.get("dataset_name") is not None else None,
            generated_at=gen_dt,
            generated_by=str(payload.get("generated_by") or "unknown"),
            generated_by_id=uuid.UUID(str(payload["generated_by_id"])),
            status=ReportStatus(str(payload["status"])),
            export_format=ReportFormat(str(payload["export_format"])),
            source_record_ids=dict(payload.get("source_record_ids") or {}),
            sections=tuple(
                ReportSection.from_dict(s)
                for s in (payload.get("sections") or ())
                if isinstance(s, dict)
            ),
            limitations=tuple(str(item) for item in (payload.get("limitations") or ())),
        )


def get_template(report_type: ReportType) -> ReportTemplate:
    """Return metadata for a supported report category."""
    return REPORT_TEMPLATES[report_type]


def redact_sensitive_text(text: str) -> str:
    """Strip OpenAI keys, app secret keys, and database URL credentials from text."""
    if not text:
        return ""
    out = _OPENAI_KEY_RE.sub("[REDACTED]", text)
    out = _DSN_CRED_RE.sub(r"\1[REDACTED]\3", out)
    try:
        cfg = get_settings()
        for secret in (cfg.openai_api_key, cfg.secret_key, cfg.airflow_password):
            clean_secret = (secret or "").strip()
            if len(clean_secret) >= 6:
                out = out.replace(clean_secret, "[REDACTED]")
    except Exception:
        pass
    return out


def sanitize_payload(value: Any) -> Any:
    """Recursively sanitize dictionaries, sequences, and strings for safe storage/export."""
    if isinstance(value, dict):
        return {str(k): sanitize_payload(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_payload(v) for v in value]
    if isinstance(value, tuple):
        return [sanitize_payload(v) for v in value]
    if isinstance(value, str):
        return redact_sensitive_text(value)
    return value
