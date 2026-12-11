"""Persistence: extensions, schema, and the system pipeline definition."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.core.constants import SYSTEM_PIPELINE_ID, SYSTEM_PIPELINE_NAME
from backend.database.schema import EXPECTED_TABLES
from backend.services.health_service import database_status


def test_schema_extensions_and_system_pipeline(db: Session) -> None:
    status = database_status(db)
    assert status.database_name == "idq_test"
    assert status.pgvector_version
    assert status.missing_tables == ()
    assert set(status.tables) == set(EXPECTED_TABLES)

    row = db.execute(
        text("SELECT id::text, description, schedule, is_active FROM pipelines WHERE name = :name"),
        {"name": SYSTEM_PIPELINE_NAME},
    ).one()
    assert row[0] == str(SYSTEM_PIPELINE_ID)
    assert row[2] is None
    assert row[3] is True
    assert "not an execution record" in row[1]
