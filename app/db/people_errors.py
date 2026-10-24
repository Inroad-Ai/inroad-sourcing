"""Closed error codes for people persistence, retention and erasure (PR #8).
Like app/db/persist_error.py, which it reuses unchanged: only an exception's
class and its SQLSTATE ever leave here, never its text - database errors can
echo bound parameters, which on these paths are names, emails and URLs.

The definer functions raise their own SQLSTATEs (class PE), and the row
guards raise 55000 naming a table or column only."""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import exc as sa_exc

from app.db.people_lease import PeopleLeaseLostError
from app.db.persist_error import classify_persist_error
from app.domain.people_outcomes import PeoplePersistErrorCode, from_persist_error
from app.domain.people_suppression import SuppressionUnavailableError


class StaleObservationError(Exception):
    """The batch was observed before the retention ceiling: writing it would
    bring back what retention removed (or is about to)."""


class PeopleDbErrorCode(StrEnum):
    REQUEST_CONFLICT = "request_conflict"  # PE001
    DERIVED_KEYS_MISSING = "derived_keys_missing"  # PE002
    INVALID_INPUT = "invalid_input"  # PE003
    UNKNOWN_REQUEST = "unknown_request"  # PE004
    PERMISSION_DENIED = "permission_denied"  # 42501
    GUARD_REFUSED = "guard_refused"  # 55000: a history/row guard
    UNIQUE_VIOLATION = "unique_violation"  # 23505
    FOREIGN_KEY_VIOLATION = "foreign_key_violation"  # 23503
    CHECK_VIOLATION = "check_violation"  # 23514
    OTHER = "other"


_BY_SQLSTATE = {
    "PE001": PeopleDbErrorCode.REQUEST_CONFLICT,
    "PE002": PeopleDbErrorCode.DERIVED_KEYS_MISSING,
    "PE003": PeopleDbErrorCode.INVALID_INPUT,
    "PE004": PeopleDbErrorCode.UNKNOWN_REQUEST,
    "42501": PeopleDbErrorCode.PERMISSION_DENIED,
    "55000": PeopleDbErrorCode.GUARD_REFUSED,
    "23505": PeopleDbErrorCode.UNIQUE_VIOLATION,
    "23503": PeopleDbErrorCode.FOREIGN_KEY_VIOLATION,
    "23514": PeopleDbErrorCode.CHECK_VIOLATION,
}


def sqlstate_of(exc: BaseException) -> str | None:
    if not isinstance(exc, sa_exc.DBAPIError):
        return None
    value = getattr(exc.orig, "sqlstate", None)
    return value if isinstance(value, str) and len(value) == 5 and value.isalnum() else None


def classify_people_db_error(exc: BaseException) -> tuple[PeopleDbErrorCode, str | None]:
    sqlstate = sqlstate_of(exc)
    return _BY_SQLSTATE.get(sqlstate or "", PeopleDbErrorCode.OTHER), sqlstate


def classify_people_persist_error(
    exc: BaseException,
) -> tuple[PeoplePersistErrorCode, str | None]:
    """For a failed batch write: the run-summary code plus SQLSTATE."""
    if isinstance(exc, PeopleLeaseLostError):
        return PeoplePersistErrorCode.LEASE_LOST, None
    if isinstance(exc, SuppressionUnavailableError):
        return PeoplePersistErrorCode.SUPPRESSION_UNAVAILABLE, None
    if isinstance(exc, StaleObservationError):
        return PeoplePersistErrorCode.STALE_OBSERVATION, None
    code, sqlstate = classify_persist_error(exc)
    return from_persist_error(code), sqlstate
