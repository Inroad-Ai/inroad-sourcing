"""First-party people provider (PR #8 Stage 3). The only people code that
touches the network. See docs/people/DESIGN.md section 6.

One collection, for one domain:
1. Site, robots first. robots.txt is read before anything else, from the
   domain or its www variant; RFC 9309: 4xx means no rules, 5xx, 429 or
   no answer means complete disallow (failed / robots_unavailable). Then
   the homepage, only if robots.txt allows "/", pinned to the robots host:
   a redirect to the other www variant is refused, that host's robots.txt
   is read and the homepage retried there, once. Any other host ends the
   run. The homepage's final host is the current site for this run.
2. Candidates, in order: the registry (pages that listed people before),
   people links on the homepage, a recent research run's stored discovery
   for the same site, and - only if those give nothing - at most three
   fixed path probes. Every one is revalidated against this run's site and
   robots (app/people/scope.py); there is no sitemap and no discovery
   fallback. At most one more page is found one hop from an about page.
3. Pages: html only, size-capped, pinned to the site host on every hop,
   robots-checked on every redirect, skipped entirely when meta robots or
   X-Robots-Tag say noindex, noarchive, nosnippet or none.
4. Extraction and assembly are pure (app/people/extract.py, assemble.py).
5. Attestation (D21): given the attempt's ObservationAttestor, every
   first-party response for a revalidated page URL is recorded as a fetch,
   and after assembly each confidently and fully parsed page of a recorded
   fetch is attested. Nothing else is: failed, skipped, truncated,
   unsupported, zero-person and ambiguous pages carry no attestation, and
   neither does anything collected without an attestor.

Every request - robots.txt, homepage, pages, retries and redirect hops -
goes through one SafeFetcher call site, which takes only a FetchTarget, and
is charged to the run's PeopleBudget. Nothing extracted from a page (a
profile URL, an email, a JSON-LD url) is ever fetched.

collect() never raises for a collection failure: it returns a report and a
(possibly empty) batch. Logs carry codes, counts and the company domain
only - never names, titles, addresses, URLs or exception text."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from app.core.logging import exception_fields
from app.discovery.homepage_parser import extract_links
from app.discovery.robots_policy import RobotsPolicy
from app.domain.people import PageObservation, PeopleBatch, PeopleProvider
from app.domain.people_attestation import FetchRecord, ObservationAttestor
from app.domain.people_budget import PeopleBudget, PeopleBudgetExceededError
from app.domain.people_outcomes import (
    PeopleFailureCode,
    PeopleProviderOutcome,
    PeopleProviderReport,
    PeopleProviderStats,
    failure_code_for_fetch,
    failure_code_for_status,
    robots_failure_for_status,
)
from app.domain.people_policy import DEFAULT_PEOPLE_POLICY, PeopleCollectionPolicy
from app.net.fetcher import FetchedResponse, FetchError, SafeFetcher
from app.people.assemble import Assembly, assemble_batch
from app.people.extract import (
    DEFAULT_EXTRACTION_LIMITS,
    ExtractionLimits,
    PageCompleteness,
    PageExtraction,
    extract_people,
    read_directives,
    site_names,
)
from app.people.pages import PRIORITY, PeoplePageKind, classify_people_page, follows_links
from app.people.scope import (
    CandidateSource,
    CurrentSite,
    FetchTarget,
    PeopleSiteHints,
    ScopeRejection,
    establish_current_site,
    plan_targets,
    probe_candidates,
    reusable_discovery_urls,
    revalidate,
    robots_target,
    site_root_target,
)
from app.signals import robots_directives
from app.signals.aliases import CompanyAliases

logger = logging.getLogger(__name__)

FP = PeopleProvider.FIRST_PARTY
_HTML_TYPES = ("text/html", "application/xhtml+xml")
_GONE = (404, 410)


@dataclass(frozen=True)
class PeopleCollection:
    batch: PeopleBatch
    report: PeopleProviderReport


class _Abort(Exception):
    """Nothing usable can be read (failed)."""

    def __init__(self, code: PeopleFailureCode) -> None:
        super().__init__(code.value)
        self.code = code


class _Stop(Exception):
    """Budget or deadline: stop fetching, keep what was read."""

    def __init__(self, code: PeopleFailureCode) -> None:
        super().__init__(code.value)
        self.code = code


class FirstPartyPeopleProvider:
    def __init__(
        self,
        *,
        policy: PeopleCollectionPolicy = DEFAULT_PEOPLE_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
        extraction: ExtractionLimits = DEFAULT_EXTRACTION_LIMITS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._policy = policy
        self._limits = policy.limits_for(FP)
        self._transport = transport
        self._extraction = extraction
        self._clock = clock

    async def collect(
        self,
        *,
        domain: str,
        budget: PeopleBudget,
        hints: PeopleSiteHints | None = None,
        attestor: ObservationAttestor | None = None,
    ) -> PeopleCollection:
        fetcher = SafeFetcher(self._limits.fetch, transport=self._transport)
        run = _Run(self, domain, budget, hints or PeopleSiteHints(), fetcher, attestor)
        try:
            return await run.execute()
        finally:
            await fetcher.aclose()


@dataclass
class _Page:
    target: FetchTarget
    kind: PeoplePageKind


@dataclass
class _Run:
    provider: FirstPartyPeopleProvider
    domain: str
    budget: PeopleBudget
    hints: PeopleSiteHints
    fetcher: SafeFetcher
    attestor: ObservationAttestor | None = None
    stats: PeopleProviderStats = field(default_factory=PeopleProviderStats)
    site: CurrentSite | None = None
    robots: RobotsPolicy | None = None
    extractions: list[PageExtraction] = field(default_factory=list)
    failures: list[PeopleFailureCode] = field(default_factory=list)
    stopped: PeopleFailureCode | None = None
    robots_blocked: int = 0
    hop_blocked: bool = False
    aliases: tuple[str, ...] = ()
    fetches: dict[str, FetchRecord] = field(default_factory=dict)

    async def execute(self) -> PeopleCollection:
        observed_at = self.provider._clock()
        try:
            home = await self._establish_site()
            pages = self._plan(home)
            await self._read(pages)
            return self._finish(observed_at)
        except _Abort as abort:
            return self._failed(observed_at, abort.code)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a bug, never a collection outcome
            logger.error(
                "people.first_party.unexpected_error",
                extra={"extra_fields": {"domain": self.domain, **exception_fields(exc)}},
            )
            return self._failed(observed_at, PeopleFailureCode.UNEXPECTED_ERROR)

    # --- site ------------------------------------------------------------------------------

    def _variants(self) -> frozenset[str]:
        return frozenset({self.domain, f"www.{self.domain}"})

    async def _establish_site(self) -> FetchedResponse:
        host = self.domain
        for attempt in range(2):
            self.robots, host = await self._read_robots(host)
            if not self.robots.is_allowed("/"):
                raise _Abort(PeopleFailureCode.ROBOTS_DISALLOWED)
            target = site_root_target(self.domain, host)
            if target is None:
                raise _Abort(PeopleFailureCode.IDENTITY_UNAVAILABLE)
            moved: list[str] = []
            home = await self._fetch(
                target,
                allowed_hosts=self._variants(),
                allow_redirect=self._homepage_hop(host, moved),
                accept=_HTML_TYPES,
                fatal=True,
            )
            if isinstance(home, PeopleFailureCode):
                if moved and attempt == 0:
                    host = moved[0]  # the other www variant: read its robots.txt first
                    continue
                raise _Abort(home)
            if not home.is_success:
                raise _Abort(failure_code_for_status(home.status_code))
            self.site = establish_current_site(self.domain, home.url)
            if self.site is None or self.site.host != host:
                raise _Abort(PeopleFailureCode.IDENTITY_UNAVAILABLE)
            text = _decode(home.body)
            # Every alias, usable or not: a "person" named like the company
            # is refused even when the name is a common word ("Linear").
            aliases = CompanyAliases.build(self.domain, site_names(text))
            self.aliases = (*aliases.usable, *aliases.refused)
            return home
        raise _Abort(PeopleFailureCode.REDIRECT_REJECTED)

    async def _read_robots(self, host: str) -> tuple[RobotsPolicy, str]:
        target = robots_target(self.domain, host)
        if target is None:
            raise _Abort(PeopleFailureCode.IDENTITY_UNAVAILABLE)
        response = await self._fetch(
            target, allowed_hosts=self._variants(), allow_redirect=None, accept=None, fatal=True
        )
        if isinstance(response, PeopleFailureCode):
            raise _Abort(PeopleFailureCode.ROBOTS_UNAVAILABLE)
        if robots_failure_for_status(response.status_code) is not None:
            raise _Abort(PeopleFailureCode.ROBOTS_UNAVAILABLE)
        landed = (urlsplit(response.url).hostname or host).lower()
        if response.is_success:
            return RobotsPolicy.parse(_decode(response.body)), landed
        if 400 <= response.status_code < 500:
            return RobotsPolicy.allow_all(), landed
        raise _Abort(PeopleFailureCode.ROBOTS_UNAVAILABLE)

    def _homepage_hop(self, host: str, moved: list[str]) -> Callable[[str], bool]:
        def allowed(url: str) -> bool:
            target_host = (urlsplit(url).hostname or "").lower()
            if target_host != host:
                if target_host in self._variants():
                    moved.append(target_host)
                return False
            return self._robots_allows(url)

        return allowed

    # --- candidates -------------------------------------------------------------------------

    def _plan(self, home: FetchedResponse) -> list[_Page]:
        assert self.site is not None
        candidates: list[tuple[str, CandidateSource, PeoplePageKind]] = []
        for url in self.hints.registry_urls:
            kind = classify_people_page(url) or PeoplePageKind.TEAM
            candidates.append((url, CandidateSource.REGISTRY, kind))
        home_directives = read_directives(_decode(home.body)) | robots_directives.from_header(
            home.robots_tags
        )
        if not home_directives & robots_directives.NOFOLLOW_DIRECTIVES:
            for link in extract_links(_decode(home.body), home.url):
                found = classify_people_page(link.url, anchor_text=link.anchor_text)
                if found is not None:
                    candidates.append((link.url, CandidateSource.HOMEPAGE_LINK, found))
        if self.hints.stored_root_url:
            urls = reusable_discovery_urls(
                self.hints.stored_root_url, self.hints.stored_urls, site=self.site
            )
            for url in urls or ():
                stored_kind = classify_people_page(url)
                if stored_kind is not None:
                    candidates.append((url, CandidateSource.STORED_DISCOVERY, stored_kind))

        planned = self._planned(candidates)
        if not planned and not self.robots_blocked:
            probes = probe_candidates(self.site, max_probes=self.provider._limits.max_probes)
            planned = self._planned(
                [(url, source, classify_people_page(url) or PeoplePageKind.TEAM)
                 for url, source in probes]
            )  # fmt: skip
        return planned

    def _planned(
        self, candidates: list[tuple[str, CandidateSource, PeoplePageKind]]
    ) -> list[_Page]:
        assert self.site is not None
        ordered = sorted(
            candidates, key=lambda item: (list(CandidateSource).index(item[1]), PRIORITY[item[2]])
        )
        kinds: dict[str, PeoplePageKind] = {}
        for url, _source, kind in ordered:
            result = revalidate(
                url, site=self.site, source=_source, robots_allows=self._robots_path
            )
            if isinstance(result, FetchTarget):
                kinds.setdefault(result.url, kind)
        plan = plan_targets(
            [(url, source) for url, source, _ in ordered],
            site=self.site,
            robots_allows=self._robots_path,
            max_targets=self.provider._limits.max_people_pages,
        )
        self.robots_blocked += plan.rejections.get(ScopeRejection.ROBOTS_DISALLOWED, 0)
        self.stats.pages_rejected_scope += sum(
            count
            for reason, count in plan.rejections.items()
            if reason not in (ScopeRejection.ROBOTS_DISALLOWED, ScopeRejection.DUPLICATE)
        )
        return [
            _Page(target, kinds.get(target.url, PeoplePageKind.TEAM)) for target in plan.targets
        ]

    # --- pages -------------------------------------------------------------------------------

    async def _read(self, pages: list[_Page]) -> None:
        assert self.site is not None
        queue = list(pages)
        seen: set[str] = set()
        hops_left = self.provider._limits.max_one_hop_pages
        try:
            while queue:
                page = queue.pop(0)
                self.hop_blocked = False
                response = await self._fetch(
                    page.target,
                    allowed_hosts=frozenset({self.site.host}),
                    allow_redirect=self._robots_allows,
                    accept=_HTML_TYPES,
                )
                if isinstance(response, PeopleFailureCode):
                    if self.hop_blocked and response is PeopleFailureCode.REDIRECT_REJECTED:
                        continue  # robots.txt refused a redirect hop: blocked, counted
                    self._page_failed(page, response)
                    continue
                if response.status_code in _GONE:
                    continue  # a probe or registry page that no longer exists
                if not response.is_success:
                    self._page_failed(page, failure_code_for_status(response.status_code))
                    continue
                final = revalidate(
                    response.url,
                    site=self.site,
                    source=page.target.source,
                    robots_allows=self._robots_path,
                )
                if not isinstance(final, FetchTarget) or final.url in seen:
                    continue
                seen.add(final.url)
                self.stats.pages_found += 1
                text = _decode(response.body)
                directives = read_directives(text) | robots_directives.from_header(
                    response.robots_tags
                )
                if directives & robots_directives.SKIP_DIRECTIVES:
                    self.stats.pages_skipped_by_directive += 1
                    continue
                self.stats.pages_read += 1
                try:
                    extraction = extract_people(
                        text,
                        page_url=final.url,
                        company_domain=self.domain,
                        company_aliases=self.aliases,
                        limits=self.provider._extraction,
                    )
                except Exception as exc:  # isolate a parser failure to its page
                    logger.error(
                        "people.first_party.extraction_failed",
                        extra={"extra_fields": {"domain": self.domain, **exception_fields(exc)}},
                    )
                    self.stats.pages_extraction_failed += 1
                    self.failures.append(PeopleFailureCode.MALFORMED_CONTENT)
                    continue
                self.extractions.append(extraction)
                if self.attestor is not None:
                    # A completed first-party response for this revalidated URL.
                    self.fetches[final.url] = self.attestor.record_fetch(final.url)
                if (
                    hops_left
                    and follows_links(page.kind)
                    and not directives & robots_directives.NOFOLLOW_DIRECTIVES
                ):
                    hop = self._one_hop(text, final.url, seen | {p.target.url for p in queue})
                    if hop is not None:
                        hops_left -= 1
                        queue.append(hop)
        except _Stop as stop:
            self.stopped = stop.code

    def _one_hop(self, html: str, base: str, known: set[str]) -> _Page | None:
        assert self.site is not None
        found = []
        for link in extract_links(html, base):
            kind = classify_people_page(link.url, anchor_text=link.anchor_text)
            if kind is None or kind is PeoplePageKind.ABOUT:
                continue
            result = revalidate(
                link.url,
                site=self.site,
                source=CandidateSource.ONE_HOP_LINK,
                robots_allows=self._robots_path,
            )
            if isinstance(result, FetchTarget) and result.url not in known:
                found.append(_Page(result, kind))
        found.sort(key=lambda page: (PRIORITY[page.kind], page.target.url))
        return found[0] if found else None

    def _page_failed(self, page: _Page, code: PeopleFailureCode) -> None:
        if page.target.source is CandidateSource.PROBE and code is PeopleFailureCode.NOT_FOUND:
            return
        self.stats.pages_failed += 1
        self.failures.append(code)

    # --- fetching ----------------------------------------------------------------------------

    async def _fetch(
        self,
        target: FetchTarget,
        *,
        allowed_hosts: frozenset[str],
        allow_redirect: Callable[[str], bool] | None,
        accept: tuple[str, ...] | None,
        fatal: bool = False,
    ) -> FetchedResponse | PeopleFailureCode:
        """The one network call site. Takes only a FetchTarget."""
        scope = self.budget.scope(FP, self.domain)
        try:
            return await asyncio.wait_for(
                self.fetcher.fetch(
                    target.url,
                    budget=scope,
                    accept_content_types=accept,
                    allowed_hosts=allowed_hosts,
                    allow_redirect=allow_redirect,
                ),
                timeout=max(scope.remaining_time(), 0.001),
            )
        except PeopleBudgetExceededError as exc:
            if fatal:
                raise _Abort(exc.code) from None
            raise _Stop(exc.code) from None
        except TimeoutError:
            if fatal:
                raise _Abort(PeopleFailureCode.DEADLINE_EXCEEDED) from None
            raise _Stop(PeopleFailureCode.DEADLINE_EXCEEDED) from None
        except FetchError as exc:
            return failure_code_for_fetch(exc.reason)

    def _robots_path(self, path: str) -> bool:
        assert self.robots is not None
        return self.robots.is_allowed(path)

    def _robots_allows(self, url: str) -> bool:
        """Every redirect hop: on the site host and allowed by robots.txt."""
        assert self.robots is not None
        parts = urlsplit(url)
        if self.site is not None and (parts.hostname or "").lower() != self.site.host:
            return False
        allowed = self.robots.is_allowed(parts.path or "/")
        if not allowed:
            self.robots_blocked += 1
            self.hop_blocked = True
        return allowed

    # --- outcome -------------------------------------------------------------------------------

    def _failed(self, observed_at: datetime, code: PeopleFailureCode) -> PeopleCollection:
        stats = PeopleProviderStats(
            requests_made=self.budget.requests_for_provider(FP),
            pages_rejected_scope=self.stats.pages_rejected_scope,
            pages_failed=self.stats.pages_failed,
            pages_skipped_by_directive=self.stats.pages_skipped_by_directive,
        )
        self._log(PeopleProviderOutcome.FAILED, code)
        return PeopleCollection(
            batch=PeopleBatch(domain=self.domain, provider=FP, observed_at=observed_at, pages=()),
            report=PeopleProviderReport(
                FP, PeopleProviderOutcome.FAILED, failure_code=code, stats=stats
            ),
        )

    def _finish(self, observed_at: datetime) -> PeopleCollection:
        if self.stats.pages_read == 0:
            if self.stats.pages_skipped_by_directive or (self.robots_blocked and not self.failures):
                return self._failed(observed_at, PeopleFailureCode.ROBOTS_DISALLOWED)
            if self.stopped:
                return self._failed(observed_at, self.stopped)
            if self.failures:
                return self._failed(observed_at, self.failures[0])
            self.stats.requests_made = self.budget.requests_for_provider(FP)
            self._log(PeopleProviderOutcome.NO_SOURCES, None)
            return PeopleCollection(
                batch=PeopleBatch(
                    domain=self.domain, provider=FP, observed_at=observed_at, pages=()
                ),
                report=PeopleProviderReport(FP, PeopleProviderOutcome.NO_SOURCES, stats=self.stats),
            )

        if not self.extractions:
            # Pages were fetched but none could be parsed: nothing usable.
            return self._failed(
                observed_at, (self.failures or [PeopleFailureCode.UNEXPECTED_ERROR])[0]
            )
        assembly = assemble_batch(
            self.domain,
            self.extractions,
            observed_at=observed_at,
            max_people=self.provider._limits.max_people_per_run,
        )
        stats = self.stats
        for extraction in self.extractions:
            page = extraction.counters
            stats.names_rejected += page.names_rejected
            stats.titles_rejected += page.titles_rejected
            stats.channels_refused_protected += page.channels_refused_protected
            stats.channels_refused_personal_domain += page.channels_refused_personal_domain
            stats.channels_unattributed += page.channels_unattributed
        for state in assembly.page_states.values():
            field_name = f"pages_{state.value}"
            setattr(stats, field_name, getattr(stats, field_name) + 1)
        counted = assembly.counters
        stats.people_candidates = counted.people_candidates
        stats.people_accepted = counted.people_accepted
        stats.ambiguous_identity = counted.ambiguous_identity
        stats.channels_accepted = counted.channels_accepted
        stats.channels_shared = counted.channels_shared
        stats.channels_dropped_ambiguous_page = counted.channels_dropped_ambiguous_page
        stats.requests_made = self.budget.requests_for_provider(FP)
        batch = self._attested(assembly)

        limits = []
        if self.stopped:
            limits.append(self.stopped)
        if assembly.limit_hit or any(extraction.limit_hit for extraction in self.extractions):
            limits.append(PeopleFailureCode.ITEM_LIMIT_REACHED)
        stats.limits_hit = list(dict.fromkeys(limits))
        reasons = limits or self.failures
        partial_code = reasons[0] if reasons else None
        outcome = PeopleProviderOutcome.PARTIAL if partial_code else PeopleProviderOutcome.SUCCEEDED
        self._log(outcome, partial_code)
        return PeopleCollection(
            batch=batch,
            report=PeopleProviderReport(FP, outcome, failure_code=partial_code, stats=stats),
        )

    def _attested(self, assembly: Assembly) -> PeopleBatch:
        """D21: attest each page fetched in this attempt and confidently,
        fully parsed (CONFIDENT after the ambiguity downgrade)."""
        if self.attestor is None:
            return assembly.batch
        pages: list[PageObservation] = []
        for page in assembly.batch.pages:
            fetch = self.fetches.get(page.normalized_url)
            confident = assembly.page_states.get(page.normalized_url) is PageCompleteness.CONFIDENT
            if fetch is not None and confident and page.complete and page.extractor_version:
                page = replace(
                    page,
                    attestation=self.attestor.attest(
                        fetch,
                        url=page.normalized_url,
                        revision_hash=page.revision_hash,
                        extractor_version=page.extractor_version,
                    ),
                )
            pages.append(page)
        return replace(assembly.batch, pages=tuple(pages))

    def _log(self, outcome: PeopleProviderOutcome, code: PeopleFailureCode | None) -> None:
        logger.info(
            "people.first_party.collected",
            extra={
                "extra_fields": {
                    "domain": self.domain,
                    "outcome": outcome.value,
                    "failure_code": code.value if code else None,
                    "requests_made": self.budget.requests_for_provider(FP),
                    "pages_read": self.stats.pages_read,
                    "people_accepted": self.stats.people_accepted,
                }
            },
        )


def _decode(body: bytes) -> str:
    return body.decode("utf-8", errors="replace")
