"""The job layer's DescribedJobs: which postings on a board already have a
stored description, read through its own short session so the ingestion
service stays free of Postgres. Never raises: on any failure it answers
empty, which only means those jobs' details are read again."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import exception_fields
from app.db import job_reads
from app.domain.job_board import BoardRef

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class DbDescribedJobs:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def described(self, ref: BoardRef) -> frozenset[str]:
        try:
            async with self._session_factory() as session:
                return await job_reads.described_external_ids(
                    session,
                    provider=ref.provider.value,
                    region=ref.region,
                    board_token_key=ref.key,
                )
        except Exception as exc:
            logger.warning(
                "job_ingest.described_lookup_failed",
                extra={"extra_fields": {"provider": ref.provider.value, **exception_fields(exc)}},
            )
            return frozenset()
