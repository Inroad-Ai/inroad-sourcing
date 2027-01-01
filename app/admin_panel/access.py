"""Only inroad-admin, with the admin:read scope, may call these routes, and
every read is read-only and bounded in time."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import timedelta

from fastapi import Depends
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel import queries
from app.core.database import get_db
from app.core.errors import AppError
from app.core.service_auth import ServiceScope, require_service_caller
from app.db.persist_error import classify_persist_error
from app.domain.job_board import PersistencePolicy, PersistErrorCode

ADMIN_CALLERS = ("inroad-admin",)
# Under the 10 s inroad-api waits for an answer.
READ_LIMITS = PersistencePolicy(
    lock_timeout=timedelta(seconds=2), statement_timeout=timedelta(seconds=8)
)

admin_reader = require_service_caller(ServiceScope.ADMIN_READ, lambda: ADMIN_CALLERS)


async def read_db(db: AsyncSession = Depends(get_db)) -> AsyncGenerator[AsyncSession, None]:
    """A read-only session. A read that takes too long is a 503, not a 500."""
    try:
        await queries.start_read(db, READ_LIMITS)
        yield db
    except DBAPIError as exc:
        code, _ = classify_persist_error(exc)
        if code in (PersistErrorCode.STATEMENT_TIMEOUT, PersistErrorCode.LOCK_TIMEOUT):
            raise AppError(
                "admin_read_timeout", "The read took too long.", status_code=503
            ) from None
        raise
