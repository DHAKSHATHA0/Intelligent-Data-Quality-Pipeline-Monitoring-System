"""Pipeline permission depends only on the signed-in role."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from backend.database.models import UserRole
from backend.services.auth_service import AuthenticatedUser
from backend.services.authorization import user_can_manage_pipelines


def _actor(role: UserRole, *, active: bool = True) -> AuthenticatedUser:
    return AuthenticatedUser(
        id=uuid.uuid4(),
        email="person@example.com",
        username="person",
        full_name="Person Example",
        role=role,
        is_active=active,
        created_at=datetime.now(timezone.utc),
    )


def test_only_active_engineers_and_administrators_manage_pipelines() -> None:
    assert user_can_manage_pipelines(_actor(UserRole.ADMIN))
    assert user_can_manage_pipelines(_actor(UserRole.DATA_ENGINEER))
    assert not user_can_manage_pipelines(_actor(UserRole.DATA_ANALYST))
    assert not user_can_manage_pipelines(_actor(UserRole.DATA_ENGINEER, active=False))
