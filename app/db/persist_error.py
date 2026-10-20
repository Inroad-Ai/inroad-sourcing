"""Turns a database/driver exception into a short, closed code that is safe
to log and to report. The exception itself is deliberately never used as
output: SQLAlchemy and Postgres error text can echo bound parameters (here:
scraped job descriptions) and key values, so only the exception's class and
its five-character SQLSTATE - which are bounded and carry no row data - ever
leave this module."""

from __future__ import annotations

import re

from sqlalchemy import exc as sa_exc

from app.domain.job_board import PersistErrorCode

_SQLSTATE = re.compile(r"^[0-9A-Z]{5}$")

_LOCK_NOT_AVAILABLE = "55P03"  # lock_timeout (or NOWAIT) expired
_QUERY_CANCELED = "57014"  # statement_timeout expired
_DEADLOCK_DETECTED = "40P01"
_CONNECTION_CLASS = "08"  # connection exception family


def classify_persist_error(exc: BaseException) -> tuple[PersistErrorCode, str | None]:
    """(code, sqlstate). `sqlstate` is None unless the driver supplied a
    well-formed one."""
    if isinstance(exc, sa_exc.TimeoutError):  # waiting for a pooled connection
        return PersistErrorCode.POOL_TIMEOUT, None
    if isinstance(exc, sa_exc.InterfaceError):  # driver/connection-level (a DBAPIError subclass)
        return PersistErrorCode.CONNECTION_ERROR, None
    if isinstance(exc, sa_exc.DBAPIError):
        sqlstate = _sqlstate_of(exc)
        if sqlstate == _LOCK_NOT_AVAILABLE:
            return PersistErrorCode.LOCK_TIMEOUT, sqlstate
        if sqlstate == _QUERY_CANCELED:
            return PersistErrorCode.STATEMENT_TIMEOUT, sqlstate
        if sqlstate == _DEADLOCK_DETECTED:
            return PersistErrorCode.DEADLOCK, sqlstate
        if exc.connection_invalidated or (sqlstate or "").startswith(_CONNECTION_CLASS):
            return PersistErrorCode.CONNECTION_ERROR, sqlstate
        return PersistErrorCode.DATABASE_ERROR, sqlstate
    if isinstance(exc, OSError):  # includes TimeoutError, ConnectionError
        return PersistErrorCode.CONNECTION_ERROR, None
    return PersistErrorCode.UNEXPECTED_ERROR, None


def _sqlstate_of(exc: sa_exc.DBAPIError) -> str | None:
    value = getattr(exc.orig, "sqlstate", None)
    return value if isinstance(value, str) and _SQLSTATE.match(value) else None
