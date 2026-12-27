"""Finds an employer's own job board by its name, for a job another site lists
(app/discovery/listed_jobs.py). Public board reads only, no paid search.

An employer with no board is remembered for a day, so the people who search
the same country do not each pay for asking again."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Protocol

from app.core.logging import exception_fields
from app.discovery.listed_jobs import boards_named, same_job
from app.domain.job_board import BoardRef, JobProvider, NormalizedJob, ScanReason
from app.services.candidate_proof import BoardScanner

logger = logging.getLogger(__name__)

_NO_BOARD = "none"
_TTL_SECONDS = 24 * 3600


class TextCache(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...


class EmployerBoards:
    def __init__(self, scanner: BoardScanner, cache: TextCache | None = None) -> None:
        self._scanner = scanner
        self._cache = cache

    async def find(
        self, company: str, slug: str, listings: Sequence[NormalizedJob]
    ) -> BoardRef | None:
        """The board that carries one of `listings`, or None."""
        key = f"sourcing:employer_board:{slug}"
        known = await cached(self._cache, key)
        if known == _NO_BOARD:
            return None
        if known:
            provider, _, token = known.partition(":")
            return BoardRef(JobProvider(provider), token)
        refs = boards_named(company, slug)
        titles = {listing.title.lower() for listing in listings}
        scans = await self._scanner.scan_boards(refs, prefer=lambda title: title.lower() in titles)
        for ref, scan in scans.items():
            if any(same_job(listing, own) for listing in listings for own in scan.jobs):
                await remember(self._cache, key, f"{ref.provider.value}:{ref.token}", _TTL_SECONDS)
                return ref
        # A board that could not be read, or has other jobs, may answer later.
        if all(ref in scans and scans[ref].reason is ScanReason.BOARD_NOT_FOUND for ref in refs):
            await remember(self._cache, key, _NO_BOARD, _TTL_SECONDS)
        return None


async def cached(cache: TextCache | None, key: str) -> str | None:
    """A cache that is down is a miss."""
    if cache is None:
        return None
    try:
        return await cache.get(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("employer_boards.cache", extra={"extra_fields": exception_fields(exc)})
        return None


async def remember(cache: TextCache | None, key: str, value: str, ttl_seconds: int) -> None:
    if cache is None:
        return
    try:
        await cache.set(key, value, ttl_seconds)
    except Exception as exc:  # noqa: BLE001 - only costs asking again
        logger.warning("employer_boards.cache", extra={"extra_fields": exception_fields(exc)})
