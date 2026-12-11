"""Stable identifiers and labels shared by services and the UI."""

from __future__ import annotations

import uuid

from backend.database.models import UserRole

SYSTEM_PIPELINE_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
SYSTEM_PIPELINE_NAME = "data_quality_pipeline"
SYSTEM_PIPELINE_DESCRIPTION = (
    "Orchestrates profiling, validation, cleaning, analytics, anomaly detection, "
    "and reporting for one dataset per run. This row is system configuration, "
    "not an execution record."
)

ROLE_LABELS: dict[UserRole, str] = {
    UserRole.ADMIN: "Administrator",
    UserRole.DATA_ANALYST: "Data analyst",
    UserRole.DATA_ENGINEER: "Data engineer",
}


def role_label(role: UserRole) -> str:
    return ROLE_LABELS[role]
