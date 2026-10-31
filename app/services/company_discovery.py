"""Public company discovery: a structured request in, deduplicated candidate
companies with official domains out. Searches go through OlostepClient under
the run's own call budget; the results are public, so they are cached in
Redis and shared across runs and callers (a cache hit costs nothing).

Resolution, strongest first: the hit's own host (a first-party careers
page), a board this service already tied to a domain from that domain's own
site, then a name search whose result must match the name. Nothing here
fetches a result page."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from app.discovery.company_candidates import (
    build_queries,
    candidate_from_hit,
    resolution_query,
    resolve_from_hits,
)
from app.domain.company_discovery import (
    DEFAULT_DISCOVERY_POLICY,
    Candidate,
    CandidateSource,
    DiscoveryPolicy,
    DiscoveryRequest,
    DiscoveryResult,
    DiscoveryUsage,
    RejectReason,
    Resolution,
)
from app.domain.olostep import (
    OlostepAuthError,
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepError,
    SearchHit,
)
from app.utils.timing import StageTimings

logger = logging.getLogger(__name__)

KnownBoardLookup = Callable[[str, str], Awaitable[str | None]]


class SearchClient(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...


class DiscoveryCache(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...


class DiscoveryProviderUnavailable(Exception):
    """The search provider refused the credential: nothing can be found."""


class CompanyDiscoveryService:
    def __init__(
        self,
        *,
        search: SearchClient,
        budget: OlostepCallBudget,
        known_board: KnownBoardLookup,
        cache: DiscoveryCache | None = None,
        policy: DiscoveryPolicy = DEFAULT_DISCOVERY_POLICY,
    ) -> None:
        self._search = search
        self._budget = budget
        self._known_board = known_board
        self._cache = cache
        self._policy = policy
        self.usage = DiscoveryUsage(max_calls=budget.max_calls)
        self._rejected: dict[str, int] = {}
        self._warnings: list[str] = []
        self.timings = StageTimings()
        self._in_flight = asyncio.Semaphore(policy.max_concurrent_searches)

    async def run(self, request: DiscoveryRequest) -> DiscoveryResult:
        queries = build_queries(request, limit=self._policy.max_query_searches)
        found: dict[str, Candidate] = {}
        hits_seen = 0
        with self.timings.stage("queries", count=len(queries)):
            results = await asyncio.gather(
                *(self._cached_search(query, kind="query") for query in queries)
            )
            for index, hits in enumerate(results):
                if hits is None:
                    continue  # budget spent before this query ran
                for hit in hits[: self._policy.max_hits_per_query]:
                    hits_seen += 1
                    parsed = candidate_from_hit(hit, query_index=index, roles=request.roles)
                    if isinstance(parsed, RejectReason):
                        self._reject(parsed)
                        continue
                    _merge(found, _key(parsed), parsed)

        excluded = {d.lower() for d in request.exclude_domains}
        resolved: dict[str, Candidate] = {}
        # Most-evidenced first, so a short budget is spent where it counts.
        ordered = sorted(found.values(), key=lambda c: -len(c.evidence))
        with self.timings.stage("resolve", count=len(ordered)):
            # In waves of as many as are still needed: concurrent, without
            # resolving (and paying for) more names than the cap can use.
            pending = ordered
            while pending and len(resolved) < request.max_candidates:
                wave_size = request.max_candidates - len(resolved)
                wave, pending = pending[:wave_size], pending[wave_size:]
                outcomes = await asyncio.gather(*(self._resolve(c) for c in wave))
                for candidate, outcome in zip(wave, outcomes, strict=True):
                    if isinstance(outcome, RejectReason):
                        self._reject(outcome)
                    elif outcome in excluded:
                        self._reject(RejectReason.EXCLUDED)
                    elif outcome in resolved:
                        _absorb(resolved[outcome], candidate)
                    elif len(resolved) < request.max_candidates:
                        resolved[outcome] = candidate

        self.usage.calls = self._budget.calls
        return DiscoveryResult(
            candidates=list(resolved.values()),
            queries=queries,
            hits_seen=hits_seen,
            rejected=dict(self._rejected),
            usage=self.usage,
            warnings=self._warnings,
            timings=self.timings.stages,
        )

    async def _resolve(self, candidate: Candidate) -> str | RejectReason:
        if candidate.domain is not None:
            candidate.resolution = candidate.resolution or Resolution.HIT_HOST
            return candidate.domain
        if candidate.ats_provider and candidate.ats_token:
            known = await self._known_board(candidate.ats_provider, candidate.ats_token)
            if known is not None:
                candidate.domain, candidate.resolution = known, Resolution.KNOWN_BOARD
                return known
        if not candidate.company_name:
            return RejectReason.UNIDENTIFIED_EMPLOYER
        hits = await self._cached_search(resolution_query(candidate.company_name), kind="resolve")
        if hits is None:
            return RejectReason.BUDGET
        outcome = resolve_from_hits(candidate.company_name, hits)
        if outcome is None:
            return RejectReason.UNRESOLVED
        if isinstance(outcome, RejectReason):
            return outcome
        candidate.domain, candidate.resolution = outcome, Resolution.NAME_SEARCH
        return outcome

    async def _cached_search(self, query: str, *, kind: str) -> list[SearchHit] | None:
        """None: the budget is spent. A failed search is an empty one."""
        with self.timings.stage("search", kind=kind) as timing:
            hits, timing["outcome"] = await self._search_once(query, kind=kind)
            return hits

    async def _search_once(self, query: str, *, kind: str) -> tuple[list[SearchHit] | None, str]:
        key = f"sourcing:discovery:{kind}:{hashlib.sha256(query.encode()).hexdigest()}"
        if self._cache is not None:
            cached = await self._cache_get(key)
            if cached is not None:
                self.usage.cache_hits += 1
                return cached, "cache_hit"
        try:
            async with self._in_flight:
                hits = await self._search.search(query)
        except OlostepBudgetExceeded:
            warning = "search budget spent before discovery finished"
            if warning not in self._warnings:
                self._warnings.append(warning)
            return None, "budget_spent"
        except OlostepAuthError:
            raise DiscoveryProviderUnavailable from None
        except OlostepError as exc:
            self.usage.failures += 1
            logger.warning("discovery.search_failed", extra={"extra_fields": {"error": str(exc)}})
            return [], "failed"
        if kind == "query":
            self.usage.query_searches += 1
        else:
            self.usage.resolution_searches += 1
        if self._cache is not None:
            ttl = (
                self._policy.search_cache_ttl_seconds
                if kind == "query"
                else self._policy.resolution_cache_ttl_seconds
            )
            payload = [{"url": h.url, "title": h.title, "description": h.description} for h in hits]
            try:
                await self._cache.set(key, json.dumps(payload), ttl)
            except Exception:  # noqa: BLE001 - a cache write failure only costs reuse
                logger.warning("discovery.cache_write_failed")
        return hits, "live"

    async def _cache_get(self, key: str) -> list[SearchHit] | None:
        try:
            raw = await self._cache.get(key) if self._cache is not None else None
            if raw is None:
                return None
            return [
                SearchHit(url=h["url"], title=h.get("title"), description=h.get("description"))
                for h in json.loads(raw)
            ]
        except Exception:  # noqa: BLE001 - an unreadable entry is a miss
            return None

    def _reject(self, reason: RejectReason) -> None:
        self._rejected[reason.value] = self._rejected.get(reason.value, 0) + 1


def _key(candidate: Candidate) -> str:
    if candidate.domain:
        return f"domain:{candidate.domain}"
    if candidate.source is CandidateSource.ATS_BOARD:
        return f"board:{candidate.ats_provider}:{candidate.ats_token}"
    return "name:" + re.sub(r"[^a-z0-9]", "", (candidate.company_name or "").lower())


def _merge(found: dict[str, Candidate], key: str, candidate: Candidate) -> None:
    if key in found:
        _absorb(found[key], candidate)
    else:
        found[key] = candidate


def _absorb(into: Candidate, other: Candidate) -> None:
    for title in other.role_titles:
        if title not in into.role_titles:
            into.role_titles.append(title)
    into.evidence.extend(other.evidence[: max(0, 5 - len(into.evidence))])
    into.company_name = into.company_name or other.company_name
    if into.ats_provider is None and other.ats_provider is not None:
        into.ats_provider, into.ats_token = other.ats_provider, other.ats_token


def result_to_dict(result: DiscoveryResult) -> dict[str, Any]:
    return {
        "schema_version": result.schema_version,
        "queries": result.queries,
        "hits_seen": result.hits_seen,
        "rejected": result.rejected,
        "usage": result.usage.to_dict(),
        "warnings": result.warnings,
        "timings": result.timings,
        "candidates": [
            {
                "domain": c.domain,
                "company_name": c.company_name,
                "source": c.source.value,
                "resolution": c.resolution.value if c.resolution else None,
                "confidence": c.confidence,
                "ats_provider": c.ats_provider,
                "role_titles": c.role_titles[:5],
                "evidence": [
                    {"url": e.url, "title": e.title, "snippet": e.snippet} for e in c.evidence[:5]
                ],
            }
            for c in result.candidates
        ],
    }
