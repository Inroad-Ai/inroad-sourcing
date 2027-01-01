"""Public company discovery: a structured request in, verified candidate
companies out, each with its official domain.

Four searches run together: a wide look in this service's own job
index (postings from boards already proven), ATS searches through
OlostepClient under the run's own call budget (search results are public, so
they are cached in Redis and shared across runs and callers; a cache hit
costs nothing), leads from public registers, and free live job searches
(live_job_search.py), whose jobs come with the employer's own site. Open-web search, read by a
model, runs only when those found few. Candidates with a board are proven by
CandidateProof (verified_via "ats_proof": a posting still listed on the
company's own board); a register lead with no board only has its site
checked (verified_via "domain_check": no open role is verified). A candidate
that cannot be verified is rejected, never guessed."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from app.core.logging import exception_fields
from app.discovery.company_candidates import (
    build_open_web_queries,
    build_queries,
    build_wide_queries,
    candidate_from_hit,
    choice_order,
    name_domains_from_hits,
    place_fit,
    resolution_query,
)
from app.discovery.visa_statement import relocation_support, visa_sponsorship
from app.domain.company_discovery import (
    DEFAULT_DISCOVERY_POLICY,
    Candidate,
    CandidateSource,
    DiscoveryPolicy,
    DiscoveryRequest,
    DiscoveryResult,
    DiscoveryUsage,
    RejectReason,
)
from app.domain.job_board import NormalizedJob
from app.domain.olostep import (
    OlostepAuthError,
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepError,
    SearchHit,
)
from app.domain.runtime_search import RuntimeSearchRequest, RuntimeSearchResult
from app.services.candidate_proof import (
    BoardScanner,
    CandidateProof,
    HnHeaders,
    KnownBoardLookup,
    OnProven,
    Pages,
    RecordScan,
    UkSponsorLookup,
)
from app.services.live_job_search import LiveSearch
from app.services.open_web_discovery import OpenWebReader
from app.services.runtime_search import RuntimeSearchService
from app.utils.timing import StageTimings

logger = logging.getLogger(__name__)

IndexLookup = Callable[[DiscoveryRequest], Awaitable[list[Candidate]]]
# Gets every company proven so far, each time one more passes.
OnFound = Callable[[list[Candidate]], Awaitable[None]]
MAX_DESCRIPTION_CHARS = 2000
_NOT_A_CITY = frozenset({"remote", "hybrid", "onsite", "worldwide", "anywhere", "global"})


class SearchClient(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...


class DiscoveryCache(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...


class DiscoveryProviderUnavailable(Exception):
    """The search provider refused the credential, or every search failed:
    nothing can be found, and saying "no matches" would be a lie."""


class CompanyDiscoveryService:
    def __init__(
        self,
        *,
        search: SearchClient,
        budget: OlostepCallBudget,
        known_board: KnownBoardLookup,
        scanner: BoardScanner,
        pages: Pages,
        record: RecordScan | None = None,
        index: IndexLookup | None = None,
        hn_headers: HnHeaders | None = None,
        uk_sponsor: UkSponsorLookup | None = None,
        open_web: OpenWebReader | None = None,
        runtime_search: RuntimeSearchService | None = None,
        live_jobs: LiveSearch | None = None,
        cache: DiscoveryCache | None = None,
        on_found: OnFound | None = None,
        policy: DiscoveryPolicy = DEFAULT_DISCOVERY_POLICY,
    ) -> None:
        self._search = search
        self._budget = budget
        self._index = index
        self._cache = cache
        self._on_found = on_found
        self._shown: dict[str, Candidate] = {}
        self._policy = policy
        self.usage = DiscoveryUsage(max_calls=budget.max_calls)
        self._rejected: dict[str, int] = {}
        self._warnings: list[str] = []
        self._query_failures = 0
        self.timings = StageTimings()
        self._in_flight = asyncio.Semaphore(policy.max_concurrent_searches)
        self._names_searched: dict[bool, int] = {False: 0, True: 0}
        self._open_web = open_web
        self._runtime_search = runtime_search
        self._live_jobs = live_jobs
        self._proof = CandidateProof(
            scanner=scanner,
            pages=pages,
            known_board=known_board,
            name_domains=self._name_domains,
            record=record,
            timings=self.timings,
            candidate_timeout=policy.proof_timeout_seconds,
            hn_headers=hn_headers,
            uk_sponsor=uk_sponsor,
            careers=self._careers_openings if open_web else None,
        )

    async def run(self, request: DiscoveryRequest) -> DiscoveryResult:
        excluded = {d.lower() for d in request.exclude_domains}
        found: dict[str, Candidate] = {}
        # The wide index and register searches run while the ATS queries wait
        # on Olostep, so they add no waiting of their own.
        runtime_task = (
            asyncio.ensure_future(
                self._runtime_search.search(RuntimeSearchRequest.from_discovery(request))
            )
            if self._runtime_search is not None
            else None
        )
        live_task = (
            asyncio.ensure_future(self._live_jobs(request)) if self._live_jobs is not None else None
        )
        await self._merge_index(request, found, excluded)
        if not request.relocation:  # relocation still needs the company's own words
            await self._show(*(c for c in found.values() if c.posting))

        try:
            queries, hits_seen = await self._ats_search(request, found)
        except BaseException:
            for task in (runtime_task, live_task):
                if task is not None:
                    task.cancel()
            raise
        if runtime_task is not None:
            await self._merge_runtime(runtime_task, found, excluded)
        live = await self._live_candidates(live_task, found, excluded)

        if queries and self._query_failures == len(queries) and not found and not live:
            raise DiscoveryProviderUnavailable
        if self._query_failures:
            self._warnings.append(f"{self._query_failures} of {len(queries)} searches failed")

        # A model read is the slowest and dearest source: only when the
        # cheaper searches found little.
        open_web_queries: list[str] = []
        if self._open_web and len(found) + len(live) < self._policy.open_web_min_found:
            open_web_queries = build_open_web_queries(
                request, limit=self._policy.max_open_web_queries
            )
            for candidate in await self._open_web_candidates(open_web_queries, request):
                _merge(found, _key(candidate), candidate)

        # Index postings first (already proven), then the most-evidenced.
        ordered = sorted(
            found.values(),
            key=lambda c: (c.source is not CandidateSource.INDEX, -len(c.evidence)),
        )[: self._to_prove(request)]
        # Live jobs come proven, so they take no proof slots.
        outcomes = await self._proof.prove(
            [*ordered, *live],
            request.roles,
            relocation=request.relocation,
            place=lambda job: place_fit(job, request),
            on_proven=self._show_allowed(excluded),
        )
        confirmed: list[Candidate] = []
        for outcome in outcomes:
            if isinstance(outcome, RejectReason):
                self._reject(outcome)
            else:
                confirmed.append(outcome)
        # More can be proven than are asked for: the closest ones are returned.
        confirmed.sort(key=lambda c: _closeness(c, request), reverse=True)

        proven: dict[str, Candidate] = {}
        for candidate in confirmed:
            if candidate.domain in excluded:
                self._reject(RejectReason.EXCLUDED)
            elif candidate.domain in proven:
                _absorb(proven[candidate.domain], candidate)
            elif candidate.domain and len(proven) < request.max_candidates:
                proven[candidate.domain] = candidate

        self.usage.calls = self._budget.calls
        return DiscoveryResult(
            candidates=list(proven.values()),
            queries=queries + open_web_queries,
            hits_seen=hits_seen,
            rejected=dict(self._rejected),
            usage=self.usage,
            warnings=self._warnings,
            timings=self.timings.stages,
        )

    async def _show(self, *candidates: Candidate) -> None:
        """Tells the caller what is proven so far. Only a view: failing to show
        it never costs the search."""
        new = {
            c.domain: c
            for c in candidates
            if c.domain and c.resolution and c.domain not in self._shown
        }
        if self._on_found is None or not new:
            return
        self._shown |= new
        try:
            await self._on_found(list(self._shown.values()))
        except Exception as exc:  # noqa: BLE001 - a view only; the stored result follows
            logger.warning(
                "discovery.partial_failed", extra={"extra_fields": exception_fields(exc)}
            )

    def _show_allowed(self, excluded: set[str]) -> OnProven:
        async def show(candidate: Candidate) -> None:
            if candidate.domain not in excluded:
                await self._show(candidate)

        return show

    def _to_prove(self, request: DiscoveryRequest) -> int:
        policy = self._policy
        if request.max_candidates <= policy.deep_above:
            return policy.max_candidates_to_prove
        return min(request.max_candidates, policy.max_candidates_to_prove_deep)

    async def _merge_index(
        self, request: DiscoveryRequest, found: dict[str, Candidate], excluded: set[str]
    ) -> None:
        if self._index is None:
            return
        try:
            with self.timings.stage("index") as timing:
                indexed = await self._index(request)
                timing["count"] = len(indexed)
        except Exception as exc:  # noqa: BLE001 - one search failing leaves the others
            logger.warning("discovery.index_failed", extra={"extra_fields": exception_fields(exc)})
            self._warnings.append("index search failed")
            return
        for candidate in indexed:
            if candidate.domain not in excluded:
                _merge(found, _key(candidate), candidate)

    async def _ats_search(
        self, request: DiscoveryRequest, found: dict[str, Candidate]
    ) -> tuple[list[str], int]:
        queries = build_queries(request, limit=self._policy.max_query_searches)
        queries += build_wide_queries(request, limit=self._policy.max_wide_searches)
        hits_seen = 0
        with self.timings.stage("queries", count=len(queries)):
            results = await asyncio.gather(
                *(self._search_with_outcome(query, kind="query") for query in queries)
            )
            results = await self._retry_failed(queries, results)
            self._query_failures = sum(1 for _, outcome in results if outcome == "failed")
            for index, (hits, _outcome) in enumerate(results):
                if hits is None:
                    continue  # budget spent before this query ran
                for hit in hits[: self._policy.max_hits_per_query]:
                    hits_seen += 1
                    parsed = candidate_from_hit(hit, query_index=index, roles=request.roles)
                    if isinstance(parsed, RejectReason):
                        self._reject(parsed)
                        continue
                    parsed.origin = "ats_search"
                    _merge(found, _key(parsed), parsed)
        return queries, hits_seen

    async def _merge_runtime(
        self,
        task: asyncio.Future[RuntimeSearchResult],
        found: dict[str, Candidate],
        excluded: set[str],
    ) -> None:
        try:
            outcome = await task
        except Exception as exc:  # noqa: BLE001 - extra candidates only; the run stands
            logger.warning("runtime_search.failed", extra={"extra_fields": exception_fields(exc)})
            self._warnings.append("runtime search failed")
            return
        for item in outcome.candidates:
            if item.candidate.domain not in excluded:
                _merge(found, _key(item.candidate), item.candidate)
        if outcome.failed_tracks:
            self._warnings.append(
                "runtime search tracks failed: " + ", ".join(outcome.failed_tracks)
            )

    async def _live_candidates(
        self,
        task: asyncio.Future[list[Candidate]] | None,
        found: dict[str, Candidate],
        excluded: set[str],
    ) -> list[Candidate]:
        if task is None:
            return []
        with self.timings.stage("live_jobs") as timing:
            candidates = await task
            timing["count"] = len(candidates)
        # A company the index already answered with keeps that answer. A job
        # another site lists goes on to be compared: the employer's own copy
        # may say only "Remote".
        return [
            c for c in candidates if c.domain not in excluded and f"domain:{c.domain}" not in found
        ]

    async def _open_web_candidates(
        self, queries: list[str], request: DiscoveryRequest
    ) -> list[Candidate]:
        if not queries or self._open_web is None:
            return []
        reader = self._open_web
        with self.timings.stage("open_web", count=len(queries)) as timing:
            hit_lists = await asyncio.gather(
                *(self._cached_search(query, kind="open_web") for query in queries)
            )
            extracted = await asyncio.gather(
                *(
                    reader.companies_from_hits(
                        (hits or [])[: self._policy.max_hits_per_query],
                        roles=request.roles,
                        query_index=len(request.roles) + index,
                    )
                    for index, hits in enumerate(hit_lists)
                )
            )
            candidates = [c for batch in extracted for c in batch]
            timing["companies"] = len(candidates)
        return candidates

    async def _careers_openings(
        self, text: str, url: str, roles: tuple[str, ...]
    ) -> list[NormalizedJob]:
        if self._open_web is None:
            return []
        return await self._open_web.postings_from_careers_page(text, page_url=url, roles=roles)

    async def _name_domains(self, candidate: Candidate) -> list[str]:
        """Open-web candidates have no board to prove them by, only their
        name: they get their own allowance so board candidates cannot spend it."""
        name = candidate.company_name or ""
        query = resolution_query(name)
        if name and await self._cache_get(_search_key(query, "resolve")) is not None:
            # Already paid for: it takes nothing from the allowance, which
            # otherwise goes to whichever companies happen to ask first.
            return name_domains_from_hits(
                name, await self._cached_search(query, kind="resolve") or []
            )
        open_web = candidate.source is CandidateSource.OPEN_WEB
        cap = (
            self._policy.max_open_web_name_searches if open_web else self._policy.max_name_searches
        )
        if not name or self._names_searched[open_web] >= cap:
            return []
        self._names_searched[open_web] += 1
        hits = await self._cached_search(query, kind="resolve")
        return name_domains_from_hits(name, hits or [])

    async def _cached_search(self, query: str, *, kind: str) -> list[SearchHit] | None:
        """None: the budget is spent. A failed search is an empty one."""
        hits, _outcome = await self._search_with_outcome(query, kind=kind)
        return hits

    async def _search_with_outcome(
        self, query: str, *, kind: str
    ) -> tuple[list[SearchHit] | None, str]:
        with self.timings.stage("search", kind=kind) as timing:
            hits, timing["outcome"] = await self._search_once(query, kind=kind)
            return hits, timing["outcome"]

    async def _retry_failed(
        self, queries: list[str], results: list[tuple[list[SearchHit] | None, str]]
    ) -> list[tuple[list[SearchHit] | None, str]]:
        """One more try, together, for the searches that failed: Olostep timed
        out on all four of a burst on 2026-11-29 and answered three of the same
        four one at a time."""
        failed = [i for i, (_, outcome) in enumerate(results) if outcome == "failed"]
        if not failed or not self._policy.retry_failed_queries:
            return results
        retried = await asyncio.gather(
            *(self._search_with_outcome(queries[i], kind="query") for i in failed)
        )
        merged = list(results)
        for index, result in zip(failed, retried, strict=True):
            merged[index] = result
        return merged

    async def _search_once(self, query: str, *, kind: str) -> tuple[list[SearchHit] | None, str]:
        key = _search_key(query, kind)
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
            if kind == "query":
                self._query_failures += 1
            logger.warning("discovery.search_failed", extra={"extra_fields": {"error": str(exc)}})
            return [], "failed"
        if kind in ("query", "open_web"):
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


def _closeness(candidate: Candidate, request: DiscoveryRequest) -> tuple[bool, bool, float, bool]:
    """(has an open posting, a recent one, how well its best one fits the role
    and place, whether that one says where it is open)."""
    if candidate.posting is None:
        return False, False, 0.0, False
    recent, fit, stated, _posted = max(
        choice_order(job, request.roles, place_fit(job, request))
        for job in (candidate.posting, *candidate.alternatives)
    )
    return True, recent, fit, stated


def _search_key(query: str, kind: str) -> str:
    return f"sourcing:discovery:{kind}:{hashlib.sha256(query.encode()).hexdigest()}"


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
    into.company_name = _fuller_name(into.company_name, other.company_name)
    into.origin = into.origin or other.origin
    if into.ats_provider is None and other.ats_provider is not None:
        into.ats_provider, into.ats_token = other.ats_provider, other.ats_token
        into.ats_region = other.ats_region


def _fuller_name(name: str | None, other: str | None) -> str | None:
    """A board's own name is often run together ("Internationalschools"); a
    search result may spell the same one out ("International Schools
    Partnership")."""
    if not name or not other:
        return name or other
    short, long = (re.sub(r"[^a-z0-9]", "", n.lower()) for n in (name, other))
    return other if " " in other and " " not in name and long.startswith(short) else name


def result_to_dict(result: DiscoveryResult) -> dict[str, Any]:
    return {
        "schema_version": result.schema_version,
        "queries": result.queries,
        "hits_seen": result.hits_seen,
        "rejected": result.rejected,
        "usage": result.usage.to_dict(),
        "warnings": result.warnings,
        "timings": result.timings,
        "candidates": [candidate_to_dict(c) for c in result.candidates],
    }


def candidate_to_dict(c: Candidate) -> dict[str, Any]:
    return {
        "domain": c.domain,
        "company_name": c.company_name,
        "source": c.source.value,
        "origin": c.origin,
        "verified_via": c.verified_via,
        "resolution": c.resolution.value if c.resolution else None,
        "confidence": c.confidence,
        "ats_provider": c.ats_provider,
        "proof_url": c.proof_url,
        "role_titles": c.role_titles[:5],
        "posting": _posting(c.posting) if c.posting else None,
        "company_evidence": {
            "visa_sponsorship": c.company_visa,
            "relocation_support": c.company_relocation,
            "url": c.company_evidence_url,
            "uk_licensed_sponsor": c.uk_licensed_sponsor,
        },
        "alternatives": [_posting(job) for job in c.alternatives],
        "evidence": [
            {"url": e.url, "title": e.title, "snippet": e.snippet} for e in c.evidence[:5]
        ],
    }


def _posting(job: NormalizedJob) -> dict[str, Any]:
    """Public facts the caller needs to judge fit. The description is cut to
    what skill matching needs; the visa and relocation statements are read
    from the full text here."""
    return {
        "title": job.title,
        "url": job.source_url,
        "locations": list(job.locations),
        "city": _city(job.locations),
        "country": job.country,
        "workplace_type": job.workplace_type.value if job.workplace_type else None,
        "employment_type": job.employment_type.value if job.employment_type else None,
        "posted_at": job.posted_at.isoformat() if job.posted_at else None,
        "description": (job.description_text or "")[:MAX_DESCRIPTION_CHARS] or None,
        "visa_sponsorship": visa_sponsorship(job.description_text).value,
        "relocation_support": relocation_support(job.description_text).value,
    }


def _city(locations: tuple[str, ...]) -> str | None:
    """The first location's city when it reads "City, Region": a lone word may
    be a country or "Remote", so it is not guessed."""
    if not locations:
        return None
    parts = [p.strip() for p in locations[0].split(",")]
    city = parts[0]
    if len(parts) < 2 or not city or len(city) > 60 or any(ch.isdigit() for ch in city):
        return None
    if city.lower() in _NOT_A_CITY or len(city) == 2 or parts[1].lower() in _NOT_A_CITY:
        return None
    return city
