"""Password hashing and session-token digests. Plaintext passwords are never stored."""

from __future__ import annotations

import hashlib
import re

import bcrypt

from backend.core.config import get_settings

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_USERNAME = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
_DUMMY_HASH: bytes | None = None


def normalize_email(email: str) -> str:
    return email.strip().lower()


def normalize_username(username: str) -> str:
    return username.strip().lower()


def password_policy_error(password: str, email: str | None = None) -> str | None:
    if len(password) < 10:
        return "Use at least 10 characters."
    if len(password.encode("utf-8")) > 72:
        return "Passwords must be at most 72 bytes because bcrypt would silently truncate them."
    if not any(character.isalpha() for character in password) or not any(character.isdigit() for character in password):
        return "Include at least one letter and one number."
    if email and password.lower() == email.strip().lower():
        return "Do not use your email address as the password."
    return None


def validate_identity(email: str, username: str, full_name: str) -> None:
    from backend.services.errors import AuthError

    if not _EMAIL.fullmatch(email) or len(email) > 320:
        raise AuthError("Enter a valid email address.", "invalid_input")
    if not _USERNAME.fullmatch(username):
        raise AuthError(
            "Usernames must start with a letter and use 3 to 32 letters, numbers, or underscores.",
            "invalid_input",
        )
    cleaned = " ".join(full_name.split())
    if len(cleaned) < 2 or len(cleaned) > 120:
        raise AuthError("Enter a name between 2 and 120 characters.", "invalid_input")
    if any(ord(character) < 32 for character in cleaned):
        raise AuthError("The name contains unsupported characters.", "invalid_input")


def hash_password(password: str) -> str:
    rounds = get_settings().password_rounds
    digest = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=rounds))
    return digest.decode("utf-8")


def verify_password(password: str, password_hash: str | None) -> bool:
    encoded = password.encode("utf-8")
    if password_hash is None:
        bcrypt.checkpw(encoded, _dummy_hash())
        return False
    try:
        return bcrypt.checkpw(encoded, password_hash.encode("utf-8"))
    except ValueError:
        bcrypt.checkpw(encoded, _dummy_hash())
        return False


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _dummy_hash() -> bytes:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = bcrypt.hashpw(
            b"not-a-real-password",
            bcrypt.gensalt(rounds=get_settings().password_rounds),
        )
    return _DUMMY_HASH
