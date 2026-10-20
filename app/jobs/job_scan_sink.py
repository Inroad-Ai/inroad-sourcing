"""Persists finished board scans, one transaction per board, through its own
sessions - independent of the research run's main session and transaction.
That independence is the point: successfully ingested jobs commit even if
LLM extraction later fails the run, and a failure persisting one board
cannot roll back another.

Failures are reported, never raised, and never logged with the database's own
error text (see app.db.persist_error): it can echo bound parameters, i.e.
scraped job descriptions. Only a short code, the exception class and the
SQLSTATE are recorded."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import job_ingest as job_ingest_db
from app.db.persist_error import classify_persist_error
from app.domain.job_board import (
    DEFAULT_PERSISTENCE_POLICY,
    ApplyReport,
    ApplyStatus,
    BoardScan,
    DiscoveredBoard,
    PersistencePolicy,
)

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class PersistingJobScanSink:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        research_run_id: UUID,
        domain: str,
        persistence: PersistencePolicy = DEFAULT_PERSISTENCE_POLICY,
    ) -> None:
        self._session_factory = session_factory
        self._research_run_id = research_run_id
        self._domain = domain
        self._persistence = persistence

    async def accept(self, board: DiscoveredBoard, scan: BoardScan) -> ApplyReport:
        try:
            async with self._session_factory() as session:
                report = await job_ingest_db.apply_board_scan(
                    session,
                    research_run_id=self._research_run_id,
                    domain=self._domain,
                    board=board,
                    scan=scan,
                    persistence=self._persistence,
                )
                await session.commit()
                return report
        except Exception as exc:
            # Leaving the `async with` rolled the transaction back, so a
            # failure (including a lock or statement timeout) leaves nothing
            # behind and the scan is simply applied by a later delivery.
            code, sqlstate = classify_persist_error(exc)
            logger.error(
                "job_ingest.persist_failed",
                extra={
                    "extra_fields": {
                        "sourcing_run_id": str(self._research_run_id),
                        "provider": board.ref.provider.value,
                        "error_code": code.value,
                        "error_class": type(exc).__name__,
                        "sqlstate": sqlstate,
                    }
                },
            )
            return ApplyReport(status=ApplyStatus.PERSIST_FAILED, error_code=code)
