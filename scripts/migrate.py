"""Create local databases (dev/test only) and apply Alembic migrations safely."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from alembic import command
from alembic.config import Config

from backend.core.config import get_settings
from backend.database.admin import ensure_databases


def upgrade(url: str) -> None:
    configuration = Config(str(ROOT / "alembic.ini"))
    configuration.set_main_option("sqlalchemy.url", url)
    command.upgrade(configuration, "head")


def main() -> None:
    settings = get_settings()
    settings.validate_for_runtime()
    if settings.app_env == "production":
        upgrade(settings.database_url)
        print("Migrated production database.")
        return

    ensure_databases(settings.database_url)
    upgraded: set[str] = set()
    for url in (settings.database_url, settings.test_database_url):
        if url in upgraded:
            continue
        upgrade(url)
        upgraded.add(url)
        print(f"Migrated {url.rsplit('/', 1)[-1]}")


if __name__ == "__main__":
    main()
