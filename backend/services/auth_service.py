"""Identity: registration, sessions, and account status. Passwords are hashed with bcrypt."""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.config import get_settings
from backend.core.security import (
    hash_password,
    hash_token,
    normalize_email,
    normalize_username,
    password_policy_error,
    validate_identity,
    verify_password,
)
from backend.database.models import LoginAttempt, User, UserRole, UserSession
from backend.services.errors import AuthError, PermissionDenied


@dataclass(frozen=True)
class AuthenticatedUser:
    id: uuid.UUID
    email: str
    username: str
    full_name: str
    role: UserRole
    is_active: bool
    created_at: datetime


def to_authenticated(user: User) -> AuthenticatedUser:
    return AuthenticatedUser(
        id=user.id,
        email=user.email,
        username=user.username,
        full_name=user.full_name,
        role=user.role,
        is_active=user.is_active,
        created_at=user.created_at,
    )


def create_user(
    session: Session,
    *,
    email: str,
    username: str,
    full_name: str,
    password: str,
    role: UserRole,
    allow_admin: bool = False,
    respect_registration_flag: bool = True,
) -> AuthenticatedUser:
    settings = get_settings()
    if respect_registration_flag and not settings.allow_registration:
        raise AuthError("Registration is closed.", "registration_closed")

    normalized_email = normalize_email(email)
    normalized_username = normalize_username(username)
    cleaned_name = " ".join(full_name.split())
    validate_identity(normalized_email, normalized_username, cleaned_name)
    policy_error = password_policy_error(password, normalized_email)
    if policy_error:
        raise AuthError(policy_error, "invalid_input")

    try:
        session.execute(text("LOCK TABLE users IN EXCLUSIVE MODE"))
        existing_email = session.scalar(select(User.id).where(User.email == normalized_email))
        existing_username = session.scalar(select(User.id).where(User.username == normalized_username))
        if existing_email or existing_username:
            raise AuthError("An account with that email or username already exists.", "duplicate_account")

        user_count = session.scalar(select(func.count()).select_from(User)) or 0
        if user_count == 0:
            assigned_role = UserRole.ADMIN
        elif role == UserRole.ADMIN and not allow_admin:
            raise AuthError("Administrator accounts cannot be self-registered.", "invalid_input")
        else:
            assigned_role = role

        user = User(
            email=normalized_email,
            username=normalized_username,
            full_name=cleaned_name,
            password_hash=hash_password(password),
            role=assigned_role,
            is_active=True,
        )
        session.add(user)
        session.flush()
        session.refresh(user)
        result = to_authenticated(user)
        session.commit()
        return result
    except AuthError:
        session.rollback()
        raise
    except IntegrityError:
        session.rollback()
        raise AuthError("An account with that email or username already exists.", "duplicate_account") from None


def login(session: Session, email: str, password: str) -> tuple[AuthenticatedUser, str]:
    normalized_email = normalize_email(email)
    if _is_locked(session, normalized_email):
        raise AuthError("Too many sign-in attempts. Try again later.", "locked")

    user = session.scalar(select(User).where(User.email == normalized_email))
    password_ok = verify_password(password, user.password_hash if user else None)
    if user is None or not password_ok:
        _record_attempt(session, normalized_email, succeeded=False)
        session.commit()
        raise AuthError("Invalid email or password.", "invalid_credentials")
    if not user.is_active:
        _record_attempt(session, normalized_email, succeeded=False)
        session.commit()
        raise AuthError("This account is disabled.", "disabled")

    settings = get_settings()
    token = secrets.token_urlsafe(32)
    session.add(
        UserSession(
            user_id=user.id,
            token_hash=hash_token(token),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=settings.session_ttl_hours),
        )
    )
    _record_attempt(session, normalized_email, succeeded=True)
    result = to_authenticated(user)
    session.commit()
    return result, token


def logout(session: Session, token: str) -> None:
    row = session.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    if row is not None and row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        session.commit()
    else:
        session.rollback()


def user_from_token(session: Session, token: str) -> AuthenticatedUser | None:
    if not token:
        return None
    row = session.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    if row is None or row.revoked_at is not None:
        return None
    if _as_utc(row.expires_at) <= datetime.now(timezone.utc):
        return None
    user = session.get(User, row.user_id)
    if user is None or not user.is_active:
        return None
    return to_authenticated(user)


def session_expires_at(session: Session, token: str) -> datetime | None:
    row = session.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    if row is None or row.revoked_at is not None:
        return None
    return _as_utc(row.expires_at)


def list_users(session: Session, actor: AuthenticatedUser) -> list[AuthenticatedUser]:
    _require_admin(actor)
    rows = session.scalars(select(User).order_by(User.created_at, User.email)).all()
    return [to_authenticated(row) for row in rows]


def set_user_active(
    session: Session,
    actor: AuthenticatedUser,
    target_id: uuid.UUID,
    *,
    active: bool,
) -> AuthenticatedUser:
    _require_admin(actor)
    if actor.id == target_id and not active:
        raise AuthError("You cannot disable your own account.", "self_disable")
    target = session.get(User, target_id)
    if target is None:
        raise AuthError("That account was not found.", "not_found")
    if target.role == UserRole.ADMIN and not active:
        other_admins = session.scalar(
            select(func.count()).select_from(User).where(
                User.role == UserRole.ADMIN,
                User.is_active.is_(True),
                User.id != target.id,
            )
        )
        if not other_admins:
            raise AuthError("At least one active administrator is required.", "last_admin")
    target.is_active = active
    if not active:
        session.execute(
            update(UserSession)
            .where(UserSession.user_id == target.id, UserSession.revoked_at.is_(None))
            .values(revoked_at=datetime.now(timezone.utc))
        )
    session.commit()
    session.refresh(target)
    return to_authenticated(target)


def _require_admin(actor: AuthenticatedUser) -> None:
    if actor.role != UserRole.ADMIN or not actor.is_active:
        raise PermissionDenied("Only an administrator can manage accounts.")


def _is_locked(session: Session, email: str) -> bool:
    settings = get_settings()
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=settings.login_window_minutes)
    failures = session.scalar(
        select(func.count()).select_from(LoginAttempt).where(
            LoginAttempt.email == email,
            LoginAttempt.succeeded.is_(False),
            LoginAttempt.created_at >= cutoff,
        )
    )
    return int(failures or 0) >= settings.login_max_failures


def _record_attempt(session: Session, email: str, *, succeeded: bool) -> None:
    session.add(LoginAttempt(email=email, succeeded=succeeded))


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
