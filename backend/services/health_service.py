"""Read-only database health used by the overview page and tests."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from backend.database.models import User
from backend.database.schema import EXPECTED_TABLES


@dataclass(frozen=True)
class DatabaseStatus:
    connected: bool
    server_version: str
    database_name: str
    pgvector_version: str | None
    tables: tuple[str, ...]
    missing_tables: tuple[str, ...]
    user_count: int


def database_status(session: Session) -> DatabaseStatus:
    version = session.execute(text("SELECT current_setting('server_version')")).scalar_one()
    database_name = session.execute(text("SELECT current_database()")).scalar_one()
    vector_version = session.execute(
        text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    ).scalar()
    table_names = session.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        )
    ).scalars().all()
    present = set(table_names)
    missing = tuple(sorted(EXPECTED_TABLES - present))
    user_count = session.scalar(select(func.count()).select_from(User)) or 0
    application_tables = tuple(name for name in table_names if name in EXPECTED_TABLES)
    return DatabaseStatus(
        connected=True,
        server_version=str(version),
        database_name=str(database_name),
        pgvector_version=str(vector_version) if vector_version else None,
        tables=application_tables,
        missing_tables=missing,
        user_count=int(user_count),
    )
