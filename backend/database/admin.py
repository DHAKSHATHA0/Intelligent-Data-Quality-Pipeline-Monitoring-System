"""Create local application databases. Identifiers come from a fixed allow-list."""

from __future__ import annotations

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ALLOWED_DATABASES: tuple[str, ...] = ("idq_app", "idq_test", "airflow")


def ensure_databases(reference_url: str) -> None:
    """Create the application, test, and empty Airflow databases, plus pgvector.

    The Airflow database stays empty until Phase 8. Airflow metadata is never
    written into the application schema.
    """
    admin_url = make_url(reference_url).set(database="postgres")
    admin_engine = create_engine(
        admin_url,
        isolation_level="AUTOCOMMIT",
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
    )
    try:
        with admin_engine.connect() as connection:
            for name in ALLOWED_DATABASES:
                exists = connection.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": name},
                ).scalar()
                if not exists:
                    connection.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin_engine.dispose()

    for name in ALLOWED_DATABASES:
        database_url = make_url(reference_url).set(database=name)
        engine = create_engine(database_url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
        try:
            with engine.begin() as connection:
                connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        finally:
            engine.dispose()
