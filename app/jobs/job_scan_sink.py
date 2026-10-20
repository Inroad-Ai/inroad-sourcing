"""Persists finished board scans, one transaction per board, through its own
sessions - independent of the research run's main session and transaction.
That independence is the point: successfully ingested jobs commit even if
LLM extraction later fails the run, and a failure persisting one board
cannot roll back another."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import job_ingest as job_ingest_db
from app.domain.job_board import ApplyReport, ApplyStatus, BoardScan, DiscoveredBoard

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class PersistingJobScanSink:
    def __init__(
        self, *, session_factory: SessionFactory, research_run_id: UUID, domain: str
    ) -> None:
        self._session_factory = session_factory
        self._research_run_id = research_run_id
        self._domain = domain

    async def accept(self, board: DiscoveredBoard, scan: BoardScan) -> ApplyReport:
        try:
            async with self._session_factory() as session:
                report = await job_ingest_db.apply_board_scan(
                    session,
                    research_run_id=self._research_run_id,
                    domain=self._domain,
                    board=board,
                    scan=scan,
                )
                await session.commit()
                return report
        except Exception:
            # Reported, not raised: persistence trouble must never fail the
            # research run. Full detail goes to the log only.
            logger.exception(
                "job_ingest.persist_failed",
                extra={
                    "extra_fields": {
                        "sourcing_run_id": str(self._research_run_id),
                        "provider": board.ref.provider.value,
                    }
                },
            )
            return ApplyReport(status=ApplyStatus.PERSIST_FAILED)
