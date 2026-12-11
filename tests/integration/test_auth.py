"""Registration, sessions, lockout, and administrator controls."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session

import pytest

from backend.database.models import LoginAttempt, User, UserRole, UserSession
from backend.services.auth_service import create_user, list_users, login, logout, set_user_active, user_from_token
from backend.services.errors import AuthError, PermissionDenied


def test_first_account_is_admin_and_later_self_registration_cannot_be_admin(db: Session) -> None:
    first = create_user(
        db,
        email="Ada@Example.com",
        username="Ada",
        full_name="Ada  Analyst",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    assert first.role == UserRole.ADMIN
    assert first.email == "ada@example.com"
    assert first.username == "ada"
    assert first.full_name == "Ada Analyst"
    stored = db.get(User, first.id)
    assert stored is not None
    assert stored.password_hash != "forest-path-19"

    with pytest.raises(AuthError) as exc:
        create_user(
            db,
            email="second@example.com",
            username="second",
            full_name="Second User",
            password="forest-path-19",
            role=UserRole.ADMIN,
        )
    assert exc.value.code == "invalid_input"

    analyst = create_user(
        db,
        email="second@example.com",
        username="second",
        full_name="Second User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    assert analyst.role == UserRole.DATA_ANALYST
    with pytest.raises(PermissionDenied):
        list_users(db, analyst)


def test_login_logout_and_expired_session(db: Session) -> None:
    create_user(
        db,
        email="grace@example.com",
        username="grace",
        full_name="Grace Hopper",
        password="forest-path-19",
        role=UserRole.DATA_ENGINEER,
    )
    user, token = login(db, "grace@example.com", "forest-path-19")
    assert user_from_token(db, token) is not None
    assert user.role == UserRole.ADMIN

    with pytest.raises(AuthError) as bad:
        login(db, "grace@example.com", "wrong-password-1")
    assert bad.value.code == "invalid_credentials"
    assert user_from_token(db, token) is not None

    logout(db, token)
    assert user_from_token(db, token) is None

    _user, fresh = login(db, "grace@example.com", "forest-path-19")
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == user.id)
        .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    )
    db.commit()
    assert user_from_token(db, fresh) is None


def test_lockout_then_window_expiry_allows_sign_in(db: Session) -> None:
    create_user(
        db,
        email="lock@example.com",
        username="lockuser",
        full_name="Lock User",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    for _ in range(8):
        with pytest.raises(AuthError) as exc:
            login(db, "lock@example.com", "wrong-password-1")
        assert exc.value.code == "invalid_credentials"
    with pytest.raises(AuthError) as locked:
        login(db, "lock@example.com", "forest-path-19")
    assert locked.value.code == "locked"

    db.execute(
        update(LoginAttempt).values(created_at=datetime.now(timezone.utc) - timedelta(minutes=30))
    )
    db.commit()
    signed_in, _token = login(db, "lock@example.com", "forest-path-19")
    assert signed_in.email == "lock@example.com"


def test_admin_disable_revokes_sessions_and_blocks_sign_in(db: Session) -> None:
    admin = create_user(
        db,
        email="root@example.com",
        username="root",
        full_name="Root Admin",
        password="forest-path-19",
        role=UserRole.DATA_ANALYST,
    )
    with pytest.raises(AuthError) as self_disable:
        set_user_active(db, admin, admin.id, active=False)
    assert self_disable.value.code == "self_disable"

    other = create_user(
        db,
        email="other@example.com",
        username="other",
        full_name="Other Admin",
        password="forest-path-19",
        role=UserRole.ADMIN,
        allow_admin=True,
    )
    _other, token = login(db, "other@example.com", "forest-path-19")
    assert user_from_token(db, token) is not None
    set_user_active(db, admin, other.id, active=False)
    assert user_from_token(db, token) is None
    with pytest.raises(AuthError) as disabled:
        login(db, "other@example.com", "forest-path-19")
    assert disabled.value.code == "disabled"

    enabled = set_user_active(db, admin, other.id, active=True)
    assert enabled.is_active
    signed_in, _restored = login(db, "other@example.com", "forest-path-19")
    assert signed_in.is_active
