"""Runtime search: when the job index answers too few candidates, look wider
in three places at once, each under one shared deadline and each allowed to
fail alone. Nothing here proves a company: every candidate goes on to
CandidateProof like the others.

- index: open postings matching any role or skill term (free, database).
- web: Olostep searches with no ATS site filter, under their own call cap.
- register: leads from public registers that already have a domain (free)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from app.core.logging import exception_fields
from app.db.runtime_search import IndexMatchRow, RegisterLeadRow
from app.discovery.company_candidates import build_runtime_queries, candidate_from_hit
from app.domain.company_discovery import (
    Candidate,
    CandidateSource,
    DiscoveryRequest,
    HitEvidence,
    RejectReason,
)
from app.domain.olostep import OlostepCallBudget, OlostepError, SearchHit
from app.domain.runtime_search import (
    RuntimeCandidate,
    RuntimeSearchPolicy,
    RuntimeSearchRequest,
    RuntimeSearchResult,
    SearchTrack,
)

logger = logging.getLogger(__name__)

IndexSearch = Callable[[list[str], str | None, int], Awaitable[list[IndexMatchRow]]]
RegisterSearch = Callable[[list[str], str | None, int], Awaitable[list[RegisterLeadRow]]]


class SearchClient(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...


class RuntimeSearchService:
    def __init__(
        self,
        *,
        index_search: IndexSearch,
        register_search: RegisterSearch,
        search: SearchClient | None,
        budget: OlostepCallBudget | None = None,
        policy: RuntimeSearchPolicy = RuntimeSearchPolicy(),  # noqa: B008
    ) -> None:
        self._index_search = index_search
        self._register_search = register_search
        # None: no Olostep key, so the web track is skipped.
        self._search = search
        self._budget = budget
        self._policy = policy

    async def search(self, request: RuntimeSearchRequest) -> RuntimeSearchResult:
        tracks: dict[SearchTrack, asyncio.Task[list[RuntimeCandidate]]] = {
            SearchTrack.INDEX: asyncio.ensure_future(self._index(request)),
            SearchTrack.WEB: asyncio.ensure_future(self._web(request)),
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
        result.olostep_calls = self._budget.calls if self._budget else 0
        return result

    async def _index(self, request: RuntimeSearchRequest) -> list[RuntimeCandidate]:
        rows = await self._index_search(
            list(request.terms),
            request.locations[0] if request.locations else None,
            self._policy.max_rows_per_track,
        )
        found: list[RuntimeCandidate] = []
        for row in rows:
            candidate = Candidate(
                source=CandidateSource.INDEX,
                company_name=None,
                domain=row.domain,
                ats_provider=row.provider,
                ats_token=row.board_token,
                ats_region=row.region,
                role_titles=[row.title],
                evidence=[
                    HitEvidence(url=row.source_url, title=row.title, snippet=None, query_index=0)
                ],
            )
            found.append(RuntimeCandidate(SearchTrack.INDEX, candidate))
        return found

    async def _web(self, request: RuntimeSearchRequest) -> list[RuntimeCandidate]:
        if self._search is None:
            return []
        discovery = DiscoveryRequest(
            roles=request.roles,
            keywords=request.keywords,
            locations=request.locations,
            remote=request.remote,
        )
        queries = build_runtime_queries(discovery, limit=self._policy.max_web_queries)
        if self._budget is not None:
            queries = queries[: self._budget.remaining]
        outcomes = await asyncio.gather(*(self._one_search(q) for q in queries))
        found: list[RuntimeCandidate] = []
        for index, hits in enumerate(outcomes):
            for hit in hits[: self._policy.max_hits_per_query]:
                parsed = candidate_from_hit(hit, query_index=index, roles=request.roles)
                if not isinstance(parsed, RejectReason):
                    found.append(RuntimeCandidate(SearchTrack.WEB, parsed))
        return found

    async def _one_search(self, query: str) -> list[SearchHit]:
        if self._search is None:
            return []
        try:
            return await self._search.search(query)
        except OlostepError as exc:
            logger.warning(
                "runtime_search.search_failed", extra={"extra_fields": exception_fields(exc)}
            )
            return []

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
                ),
            )
            for row in rows
        ]
