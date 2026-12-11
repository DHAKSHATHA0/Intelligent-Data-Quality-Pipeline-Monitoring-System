"""Password policy and hashing."""

from __future__ import annotations

from backend.core.security import hash_password, hash_token, password_policy_error, verify_password


def test_password_policy_rejects_short_and_email_passwords() -> None:
    assert password_policy_error("short1") is not None
    assert password_policy_error("letters-only") is not None
    assert password_policy_error("analyst@example.com", "analyst@example.com") is not None
    assert password_policy_error("x" * 73 + "1") is not None


def test_password_policy_accepts_a_mixed_password() -> None:
    assert password_policy_error("forest-path-19") is None


def test_hash_round_trip_and_token_digest() -> None:
    hashed = hash_password("forest-path-19")
    assert hashed != "forest-path-19"
    assert verify_password("forest-path-19", hashed)
    assert not verify_password("forest-path-18", hashed)
    assert not verify_password("forest-path-19", None)
    digest = hash_token("session-token")
    assert digest != "session-token"
    assert len(digest) == 64
