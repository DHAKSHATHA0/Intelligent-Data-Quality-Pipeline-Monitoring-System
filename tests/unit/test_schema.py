"""Schema metadata matches the documented table set."""

from __future__ import annotations

from backend.database.base import Base
from backend.database.models import UserRole
from backend.database.schema import EXPECTED_TABLES


def test_metadata_contains_exactly_the_expected_tables() -> None:
    import backend.database.models  # noqa: F401

    assert set(Base.metadata.tables) == set(EXPECTED_TABLES)


def test_user_role_enum_stores_values() -> None:
    from backend.database.models import User

    assert list(User.__table__.c.role.type.enums) == [role.value for role in UserRole]
