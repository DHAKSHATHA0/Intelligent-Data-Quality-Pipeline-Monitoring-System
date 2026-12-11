"""Database calls for the UI. Connection failures stay generic in the page."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TypeVar

from sqlalchemy.exc import OperationalError

from backend.database.session import session_scope

logger = logging.getLogger(__name__)
T = TypeVar("T")


class DatabaseUnavailable(Exception):
    """The application database could not be reached."""


def call_db(func: Callable, *args, **kwargs):
    try:
        with session_scope() as session:
            return func(session, *args, **kwargs)
    except OperationalError:
        logger.error("database_unavailable error_type=OperationalError")
        raise DatabaseUnavailable("The application database is unavailable.") from None
