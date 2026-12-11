"""Runtime settings reject production use of local secrets."""

from __future__ import annotations

import pytest

from backend.core.config import Settings


def test_production_rejects_the_development_secret() -> None:
    settings = Settings(
        app_env="production",
        secret_key="dev-only-change-me",
        database_url="postgresql+psycopg://idq:real-password@db.example/idq",
        password_rounds=12,
    )
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        settings.validate_for_runtime()


def test_production_rejects_the_local_database_password() -> None:
    settings = Settings(
        app_env="production",
        secret_key="a-production-secret-that-is-long-enough",
        database_url="postgresql+psycopg://idq:idq_dev_password@db.example/idq",
        password_rounds=12,
    )
    with pytest.raises(RuntimeError, match="database password"):
        settings.validate_for_runtime()


def test_development_allows_local_defaults() -> None:
    settings = Settings(
        app_env="development",
        secret_key="dev-only-change-me",
        database_url="postgresql+psycopg://idq:idq_dev_password@localhost:5433/idq_app",
        password_rounds=4,
    )
    settings.validate_for_runtime()
