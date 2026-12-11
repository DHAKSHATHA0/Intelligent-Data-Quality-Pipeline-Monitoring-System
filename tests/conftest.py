"""Pytest fixtures. Integration tests use the migrated idq_test database."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


@pytest.fixture(scope="session", autouse=True)
def _fast_password_hashes() -> None:
    os.environ["PASSWORD_ROUNDS"] = "4"
    os.environ["APP_ENV"] = "development"
    from backend.core.config import get_settings

    get_settings.cache_clear()


@pytest.fixture(scope="session")
def test_database_url() -> str:
    from backend.core.config import get_settings

    return get_settings().test_database_url


@pytest.fixture(scope="session")
def migrated_engine(test_database_url: str) -> Iterator[Engine]:
    from alembic import command
    from alembic.config import Config

    from backend.core.config import get_settings
    from backend.database.admin import ensure_databases

    settings = get_settings()
    try:
        ensure_databases(settings.database_url)
    except Exception as exc:
        pytest.skip(f"PostgreSQL is not available: {exc}")

    for url in (settings.database_url, settings.test_database_url):
        configuration = Config(str(ROOT / "alembic.ini"))
        configuration.set_main_option("sqlalchemy.url", url)
        command.upgrade(configuration, "head")

    engine = create_engine(test_database_url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:
        engine.dispose()
        pytest.skip(f"PostgreSQL test database is not available: {exc}")
    yield engine
    engine.dispose()


@pytest.fixture
def db(migrated_engine: Engine) -> Iterator[Session]:
    with migrated_engine.begin() as connection:
        connection.execute(text("TRUNCATE TABLE users RESTART IDENTITY CASCADE"))
        connection.execute(text("TRUNCATE TABLE login_attempts"))
        connection.execute(
            text(
                """
                INSERT INTO pipelines (id, name, description, is_active)
                VALUES (
                    '11111111-1111-4111-8111-111111111111',
                    'data_quality_pipeline',
                    'Orchestrates profiling, validation, cleaning, analytics, anomaly detection, and reporting for one dataset per run. This row is system configuration, not an execution record.',
                    true
                )
                ON CONFLICT (name) DO NOTHING
                """
            )
        )
    factory = sessionmaker(bind=migrated_engine, expire_on_commit=False)
    session = factory()
    try:
        yield session
    finally:
        session.close()
