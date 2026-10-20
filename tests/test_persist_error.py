"""classify_persist_error: a closed vocabulary out, and nothing from the
exception's text (which can echo scraped job content) ever passes through."""

from __future__ import annotations

import pytest
from sqlalchemy import exc as sa_exc

from app.db.persist_error import classify_persist_error
from app.domain.job_board import PersistErrorCode


class FakeDriverError(Exception):
    def __init__(self, message: str = "driver says no", sqlstate: object = None) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def dbapi_error(sqlstate: object = None, message: str = "boom", **kwargs) -> sa_exc.DBAPIError:
    return sa_exc.DBAPIError(
        "INSERT ...", {"description": message}, FakeDriverError(message, sqlstate), **kwargs
    )


@pytest.mark.parametrize(
    ("sqlstate", "code"),
    [
        ("55P03", PersistErrorCode.LOCK_TIMEOUT),
        ("57014", PersistErrorCode.STATEMENT_TIMEOUT),
        ("40P01", PersistErrorCode.DEADLOCK),
        ("08006", PersistErrorCode.CONNECTION_ERROR),
        ("08001", PersistErrorCode.CONNECTION_ERROR),
        ("22021", PersistErrorCode.DATABASE_ERROR),
        ("23505", PersistErrorCode.DATABASE_ERROR),
        (None, PersistErrorCode.DATABASE_ERROR),
    ],
)
def test_sqlstates_map_to_codes(sqlstate, code):
    assert classify_persist_error(dbapi_error(sqlstate)) == (code, sqlstate)


def test_an_invalidated_connection_is_a_connection_error():
    assert classify_persist_error(dbapi_error("57P01", connection_invalidated=True))[0] is (
        PersistErrorCode.CONNECTION_ERROR
    )


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (sa_exc.TimeoutError(), PersistErrorCode.POOL_TIMEOUT),
        (TimeoutError("connect"), PersistErrorCode.CONNECTION_ERROR),
        (ConnectionResetError("reset"), PersistErrorCode.CONNECTION_ERROR),
        (sa_exc.InterfaceError("stmt", {}, Exception("x")), PersistErrorCode.CONNECTION_ERROR),
        (RuntimeError("bug"), PersistErrorCode.UNEXPECTED_ERROR),
        (ValueError("bug"), PersistErrorCode.UNEXPECTED_ERROR),
    ],
)
def test_non_database_failures_map_to_generic_codes(error, code):
    assert classify_persist_error(error) == (code, None)


@pytest.mark.parametrize(
    "hostile", ["'; DROP TABLE x;--", "55P03 extra", "55p03", "", 55003, ["55P03"], "A" * 500]
)
def test_a_malformed_sqlstate_is_never_passed_through(hostile):
    code, sqlstate = classify_persist_error(dbapi_error(hostile))
    assert sqlstate is None
    assert code is PersistErrorCode.DATABASE_ERROR


def test_nothing_from_the_exception_text_survives():
    secret = "SCRAPED-DESCRIPTION-SENTINEL"
    code, sqlstate = classify_persist_error(dbapi_error("22021", secret))
    assert secret not in f"{code.value} {sqlstate}"
    assert all(secret not in member.value for member in PersistErrorCode)
