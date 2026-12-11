"""Honest delivery status shown in the application. Tests guard later phases."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Phase:
    number: int
    name: str
    state: str
    summary: str


PHASES: tuple[Phase, ...] = (
    Phase(0, "Architecture", "complete", "Architecture, schema design, and repository layout."),
    Phase(
        1,
        "Foundation",
        "complete",
        "Streamlit, PostgreSQL, migrations, authentication, and local Docker.",
    ),
    Phase(
        2,
        "Dataset ingestion",
        "complete",
        "CSV/XLSX/JSON validation, local storage abstraction, metadata, and sharing.",
    ),
    Phase(
        3,
        "Profiling",
        "complete",
        "DataProfiler statistics, historical snapshots, and comparison charts.",
    ),
    Phase(
        4,
        "Data quality",
        "complete",
        "Configurable rules, Great Expectations adapter, weighted scoring, and history.",
    ),
    Phase(
        5,
        "Cleaning",
        "complete",
        "Versioned cleaning pipelines, preview, approval, and processed storage.",
    ),
    Phase(
        6,
        "Analytics",
        "complete",
        "EDA, configurable KPIs, Plotly charts, AST-validated SQL, and Power BI exports.",
    ),
    Phase(
        7,
        "Anomaly detection",
        "complete",
        "Statistical (Z/MAD/IQR), Isolation Forest, volume/schema drift, and time-series.",
    ),
    Phase(
        8,
        "Airflow",
        "complete",
        "data_quality_pipeline DAG, schedule dispatcher, run tracking, and Streamlit UI.",
    ),
    Phase(
        9,
        "Monitoring",
        "complete",
        "Prometheus exporters, Alertmanager rules, and provisioned Grafana dashboards.",
    ),
    Phase(
        10,
        "GenAI assistant",
        "complete",
        "RAG documentation, pgvector retrieval, live database evidence, and assistant UI.",
    ),
    Phase(
        11,
        "Reporting",
        "complete",
        "Auditable PDF/CSV report builders, report history persistence, and RBAC export UI.",
    ),
    Phase(
        12,
        "Integration and AWS",
        "complete",
        "End-to-end integration, S3 storage, hardened containers, readiness checks, and Terraform IaC.",
    ),
)


def completed_phase_numbers() -> set[int]:
    return {phase.number for phase in PHASES if phase.state == "complete"}
