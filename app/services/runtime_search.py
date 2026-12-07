"""Runtime search: beside its ATS queries, discovery always looks in two more
places at once, under one shared deadline and each allowed to fail alone.
Nothing here proves a company: every candidate goes on to CandidateProof
like the others.

- index: open postings seen in the last week that match any role or skill
  term, in the title or the description (free, database). Each carries its
  posting and its board's proven owner, so proof lets it through.
- register: leads from public registers that already have a domain (free)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from app.core.logging import exception_fields
from app.db.job_reads import IndexPostingRow
from app.db.runtime_search import RegisterLeadRow
from app.domain.company_discovery import Candidate, CandidateSource
from app.domain.runtime_search import (
    RuntimeCandidate,
    RuntimeSearchPolicy,
    RuntimeSearchRequest,
    RuntimeSearchResult,
    SearchTrack,
)
from app.services.job_index import candidate_from_row

logger = logging.getLogger(__name__)

# (terms, place, limit, seen_since)
IndexSearch = Callable[[list[str], str | None, int, datetime], Awaitable[list[IndexPostingRow]]]
RegisterSearch = Callable[[list[str], str | None, int], Awaitable[list[RegisterLeadRow]]]


class RuntimeSearchService:
    def __init__(
        self,
        *,
        index_search: IndexSearch,
        register_search: RegisterSearch,
        policy: RuntimeSearchPolicy = RuntimeSearchPolicy(),  # noqa: B008
    ) -> None:
        self._index_search = index_search
        self._register_search = register_search
        self._policy = policy

    async def search(self, request: RuntimeSearchRequest) -> RuntimeSearchResult:
        tracks: dict[SearchTrack, asyncio.Task[list[RuntimeCandidate]]] = {
            SearchTrack.INDEX: asyncio.ensure_future(self._index(request)),
            SearchTrack.REGISTER: asyncio.ensure_future(self._register(request)),
        }
        done, pending = await asyncio.wait(tracks.values(), timeout=self._policy.timeout_seconds)
        for task in pending:
            task.cancel()
        result = RuntimeSearchResult()
        seen: set[str] = set()
        for track, task in tracks.items():
            if task in pending:
                result.failed_tracks.append(track.value)
                continue
            if task.cancelled() or task.exception() is not None:
                exc = task.exception() if not task.cancelled() else None
                logger.warning(
                    "runtime_search.track_failed",
                    extra={
                        "extra_fields": {
                            "track": track.value,
                            **(exception_fields(exc) if exc else {}),
                        }
                    },
                )
                result.failed_tracks.append(track.value)
                continue
            for found in task.result():
                key = found.domain or f"name:{(found.company_name or '').lower()}"
                if key not in seen and len(result.candidates) < self._policy.max_candidates:
                    seen.add(key)
                    result.candidates.append(found)
        if pending:
            logger.warning(
                "runtime_search.timed_out",
                extra={
                    "extra_fields": {"tracks": [t.value for t in tracks if tracks[t] in pending]}
                },
            )
        return result

    async def _index(self, request: RuntimeSearchRequest) -> list[RuntimeCandidate]:
        rows = await self._index_search(
            list(request.terms),
            request.locations[0] if request.locations else None,
            self._policy.max_rows_per_track,
            datetime.now(UTC) - self._policy.index_window,
        )
        return [RuntimeCandidate(SearchTrack.INDEX, candidate_from_row(row)) for row in rows]

    async def _register(self, request: RuntimeSearchRequest) -> list[RuntimeCandidate]:
        rows = await self._register_search(
            list(request.terms),
            request.locations[-1] if request.locations else None,
            self._policy.max_rows_per_track,
        )
        return [
            RuntimeCandidate(
                SearchTrack.REGISTER,
                Candidate(
                    source=CandidateSource.COMPANY_SITE,
                    company_name=row.company_name,
                    domain=row.domain,
                    evidence=[],
                    origin="register",
                ),
            )
            for row in rows
        ]
