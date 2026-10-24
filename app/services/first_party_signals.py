"""First-party company-signal provider (PR #7 Stage 3, DESIGN.md section 6).

collect() reads a company's own news feeds, newsroom/press/blog listing
pages and article pages, classifies them deterministically
(app/signals/classifier.py) and returns one SignalBatch - the contract
app/db/signal_ingest.apply_signal_batch persists. It never touches the
database and never raises for a collection failure: a failure is an
outcome (failed / partial / no_sources) with a closed failure code.
Wiring it to leases, the registry and the worker is Stage 5.

Network discipline:
- The company's site is its domain itself (bare or www). The homepage is
  fetched pinned to those two hosts, so a redirect to another host - an
  acquirer, a parent brand, a blogging platform - is refused
  (`redirect_rejected`): whose site it is cannot be told from the redirect.
  A rebranded company is collected under its new domain.
- Every request goes through SafeFetcher (SSRF checks on every hop) with
  `allowed_hosts` pinned to the one host whose robots.txt was read (https
  only), so a redirect off it is refused, not followed. Same-site URLs on
  the other www variant are fetched on that host. Article and feed URLs
  found in content are fetched only if they are on the site.
- Every request attempt - retries and redirect hops included, since
  SafeFetcher charges each - is charged to one ScopedSignalBudget (run,
  provider, host). The discovery fallback, which meters itself, is reserved
  from the same budget first and settled on what it reports. Nothing is
  outside the run's request ceiling.
- robots.txt with RFC 9309 semantics: 4xx means no rules; 5xx, 429, a
  network failure or an off-site redirect means "unreachable", and nothing
  else is fetched (failed / robots_unavailable). It is read right after the
  homepage and before the discovery fallback, which therefore never runs
  for a site whose robots.txt is unavailable or disallows its homepage.
  Every source and article URL, and every redirect hop, is checked against
  it. Pages whose meta robots say noindex / noarchive / nosnippet / none are
  skipped entirely.
- The company's names (aliases, and the identity GDELT queries by) come
  from its homepage only - never from listing or article pages, whose
  JSON-LD routinely names partners, customers and publishers.
- Feed entries are used as published (the feed is meant for syndication);
  only fetching an article URL is subject to robots.txt.

What is kept: titles, dates, short excerpts (via the batch); article bodies
are classified in memory and dropped."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from app.core.logging import exception_fields
from app.discovery.robots_policy import RobotsPolicy
from app.discovery.scope_policy import classify_scope
from app.discovery.url_normalizer import normalize
from app.domain.budget import SignalBudget, SignalBudgetExceededError
from app.domain.signal_batch import (
    CompanyIdentity,
    GoneObservation,
    ObservedItem,
    RegisteredSource,
    SignalBatch,
    SourceFoundVia,
    SourceRegistration,
    SourceRegistryKind,
)
from app.domain.signal_outcomes import ProviderOutcome, ProviderStats
from app.domain.signal_policy import (
    DEFAULT_SIGNAL_POLICY,
    SIGNAL_SOURCE_PAGE_TYPES,
    SignalCollectionPolicy,
)
from app.domain.signals import (
    MAX_DESCRIPTION_CHARS,
    EvidenceExcerpt,
    EvidenceKind,
    IdentityAssessment,
    InvalidSignalError,
    PublishedAt,
    PublishedAtSource,
    PublisherRelation,
    SignalCandidate,
    SignalFailureCode,
    SignalProvider,
    SourceItem,
    SourceKind,
    failure_code_for_fetch,
    failure_code_for_status,
    is_source_gone_status,
    site_key,
)
from app.domain.website_discovery import (
    DiscoveryFatalError,
    PageType,
    SiteScope,
    WebsiteDiscoveryResult,
)
from app.net.fetcher import FetchedResponse, FetchError, SafeFetcher
from app.services.website_discovery import WebsiteDiscoveryService
from app.signals import robots_directives
from app.signals.aliases import CompanyAliases
from app.signals.article import parse_article
from app.signals.classifier import TextBlock, classify
from app.signals.dates import plausible
from app.signals.feeds import (
    FEED_CONTENT_TYPES,
    FeedEntry,
    FeedParseError,
    looks_like_feed,
    parse_feed,
)
from app.signals.text import truncate
from app.utils.domain import is_valid_domain

logger = logging.getLogger(__name__)

FP = SignalProvider.FIRST_PARTY
DiscoverFn = Callable[[str], Awaitable[WebsiteDiscoveryResult]]

_HTML_TYPES = ("text/html", "application/xhtml+xml")
_SOURCE_TYPES = (*_HTML_TYPES, *FEED_CONTENT_TYPES)
# A registry source failing this many times in a row is tried only after
# the healthy ones.
_UNHEALTHY_AFTER = 3
_LISTING_NOISE = ("page/", "tag/", "tags/", "category/", "categories/", "author/", "authors/")
# Path segments that make a link under a listing another listing, not an
# article ("/press" -> "/press/press-releases", "/news/2026").
_LISTING_SEGMENTS = frozenset(
    {
        "press",
        "press-releases",
        "press-release",
        "pressreleases",
        "news",
        "newsroom",
        "coverage",
        "in-the-news",
        "media",
        "media-coverage",
        "blog",
        "articles",
        "stories",
        "announcements",
        "updates",
        "all",
        "archive",
        "archives",
        "latest",
    }
)
_INDEX_PAGE_TYPES = SIGNAL_SOURCE_PAGE_TYPES - {PageType.HOME}


@dataclass(frozen=True)
class FirstPartyRequest:
    """What the caller (Stage 5) knows before collecting: the registry's
    sources and, if recent, a research run's stored discovery."""

    domain: str
    registered: tuple[RegisteredSource, ...] = ()
    stored_discovery: WebsiteDiscoveryResult | None = None


class FirstPartySignalProvider:
    def __init__(
        self,
        *,
        policy: SignalCollectionPolicy = DEFAULT_SIGNAL_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
        discover: DiscoverFn | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._policy = policy
        self._transport = transport
        self._discover = discover or self._default_discover
        self._clock = clock

    async def _default_discover(self, domain: str) -> WebsiteDiscoveryResult:
        service = WebsiteDiscoveryService(
            policy=self._policy.discovery_fallback, transport=self._transport
        )
        return await service.discover(domain)

    async def collect(self, request: FirstPartyRequest, budget: SignalBudget) -> SignalBatch:
        fetcher = SafeFetcher(self._policy.fetch, transport=self._transport)
        run = _Collection(self, request, budget, fetcher)
        try:
            return await run.execute()
        finally:
            await fetcher.aclose()


class _Stop(Exception):
    """Budget or deadline exhausted: stop fetching, keep what was read."""

    def __init__(self, code: SignalFailureCode) -> None:
        super().__init__(code.value)
        self.code = code


class _Abort(Exception):
    """Nothing usable can be read at all."""

    def __init__(self, code: SignalFailureCode) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass
class _Source:
    url: str
    kind: SourceRegistryKind | None  # None: the homepage, read only for feed links
    found_via: SourceFoundVia


@dataclass
class _Plan:
    """One item to observe: a feed entry, possibly upgraded to its page."""

    url: str
    entry: FeedEntry | None = None
    # False when the feed said nofollow: use the entry, never fetch its page.
    followable: bool = True


@dataclass
class _Observed:
    source: SourceItem
    blocks: list[TextBlock]
    description: str | None
    complete: bool


@dataclass
class _Collection:
    provider: FirstPartySignalProvider
    request: FirstPartyRequest
    budget: SignalBudget
    fetcher: SafeFetcher
    stats: ProviderStats = field(default_factory=ProviderStats)
    failures: list[SignalFailureCode] = field(default_factory=list)
    stop: SignalFailureCode | None = None
    site: str = ""
    root_host: str = ""
    robots: RobotsPolicy | None = None
    site_names: list[str] = field(default_factory=list)
    registrations: dict[str, SourceRegistration] = field(default_factory=dict)
    entries: list[tuple[FeedEntry, bool]] = field(default_factory=list)  # (entry, followable)
    article_links: list[str] = field(default_factory=list)
    observed: list[_Observed] = field(default_factory=list)
    gone: list[GoneObservation] = field(default_factory=list)
    sources_found: int = 0
    sources_read: int = 0
    # Registry rows / a stored discovery dropped because they are not on the
    # company's current site.
    stale_historical: int = 0
    # Responses already fetched (the homepage, when resolving the current
    # site), keyed by URL - read once, never twice.
    prefetched: dict[str, FetchedResponse] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.started_at = self.provider._clock()
        self.limits = self.provider._policy.limits_for(FP)

    # --- the flow -------------------------------------------------------------

    async def execute(self) -> SignalBatch:
        try:
            try:
                candidates = await self._resolve_sources()
            except _Abort as abort:
                return self._batch(ProviderOutcome.FAILED, abort.code, items=())
            # A budget or deadline stop ends fetching, not the provider:
            # whatever was read - including dated feed entries that need no
            # fetch - is still observed.
            await self._read_sources(candidates)
            await self._read_items()
            return self._finish()
        except Exception as exc:
            # A bug costs this provider, not the run - and the log never
            # echoes scraped content: class and code location only.
            logger.error(
                "signals.first_party.unexpected_error",
                extra={"extra_fields": exception_fields(exc)},
            )
            return self._batch(ProviderOutcome.FAILED, SignalFailureCode.UNEXPECTED_ERROR, items=())

    def _stopped(self, stop: _Stop) -> None:
        self.stop = self.stop or stop.code
        self._limit(stop.code)

    async def _resolve_sources(self) -> list[_Source]:
        """Historical sources (the registry, a stored discovery) are only
        hints. The company's *current* site is established now, by fetching
        its domain's homepage; only historical URLs on that site survive,
        and each is still scope-, robots- and SSRF-checked when fetched."""
        if not is_valid_domain(self.request.domain):
            raise _Abort(SignalFailureCode.UNSAFE_URL)
        healthy = [
            source
            for source in self.request.registered
            if source.consecutive_failures < _UNHEALTHY_AFTER
        ]
        registered = healthy + [s for s in self.request.registered if s not in healthy]
        stored = self.request.stored_discovery

        await self._resolve_current_site()
        try:
            await self._load_robots()
        except _Stop as stop:
            raise _Abort(stop.code) from stop
        if not self._allowed(self._root_url):
            raise _Abort(SignalFailureCode.ROBOTS_DISALLOWED)
        current = [
            _Source(_https(source.normalized_url), source.kind, SourceFoundVia.REGISTRY)
            for source in registered
            if source.site == self.site and self._on_site(source.normalized_url)
        ]
        self.stale_historical = len(registered) - len(current)
        if current:
            return [_Source(self._root_url, None, SourceFoundVia.REGISTRY), *current]
        if stored is not None and self._on_site(stored.root_url):
            return self._from_discovery(stored, SourceFoundVia.STORED_DISCOVERY, keep_root=True)
        if stored is not None:
            self.stale_historical += 1
        if not self.provider._policy.discovery_fallback_enabled:
            return [_Source(self._root_url, None, SourceFoundVia.FEED_AUTODISCOVERY)]
        return self._from_discovery(await self._discover(), SourceFoundVia.OWN_DISCOVERY)

    async def _resolve_current_site(self) -> None:
        """GET https://<domain>/, pinned to the domain and its www variant
        (every hop SSRF-checked; a redirect to any other host is refused).
        Its final host is the site; the response is kept for feed
        autodiscovery."""
        domain = site_key(self.request.domain)
        scope = self.budget.scope(FP, self.request.domain)
        try:
            response = await asyncio.wait_for(
                self.fetcher.fetch(
                    f"https://{self.request.domain}/",
                    budget=scope,
                    accept_content_types=_HTML_TYPES,
                    allowed_hosts=frozenset({domain, f"www.{domain}"}),
                ),
                timeout=scope.remaining_time(),
            )
        except SignalBudgetExceededError as exc:
            raise _Abort(exc.code) from exc
        except TimeoutError as exc:
            raise _Abort(SignalFailureCode.DEADLINE_EXCEEDED) from exc
        except FetchError as exc:
            raise _Abort(failure_code_for_fetch(exc.reason)) from exc
        if not response.is_success:
            raise _Abort(failure_code_for_status(response.status_code))
        self._set_root(response.url)
        self.prefetched[self._root_url] = response

    def _from_discovery(
        self,
        discovery: WebsiteDiscoveryResult,
        found_via: SourceFoundVia,
        *,
        keep_root: bool = False,
    ) -> list[_Source]:
        if not keep_root and site_key(urlsplit(discovery.root_url).hostname or "") != self.site:
            # Discovery followed the homepage somewhere else: not this company's site.
            raise _Abort(SignalFailureCode.REDIRECT_REJECTED)
        pages = sorted(
            (
                page
                for page in discovery.pages
                if page.page_type in _INDEX_PAGE_TYPES
                and classify_scope(page.url, root_hostname=self.root_host) is SiteScope.ROOT_SITE
            ),
            key=lambda page: (-page.priority, page.normalized_url),
        )
        return [_Source(self._root_url, None, found_via)] + [
            _Source(_https(normalize(page.url)), SourceRegistryKind.INDEX_PAGE, found_via)
            for page in pages
        ]

    async def _discover(self) -> WebsiteDiscoveryResult:
        """The reduced discovery, reserved from the signal budget first:
        all-or-nothing, settled to what discovery reports, fully charged if
        it fails before reporting."""
        fallback = self.provider._policy.discovery_fallback
        scope = self.budget.scope(FP, self.request.domain)
        try:
            reservation = scope.reserve(fallback.max_total_requests)
        except SignalBudgetExceededError as exc:
            raise _Abort(exc.code) from exc
        try:
            result = await asyncio.wait_for(
                self.provider._discover(self.request.domain), timeout=scope.remaining_time()
            )
        except DiscoveryFatalError as exc:
            raise _Abort(failure_code_for_fetch(exc.reason)) from exc
        except TimeoutError as exc:
            raise _Abort(SignalFailureCode.DEADLINE_EXCEEDED) from exc
        reservation.settle(result.stats.requests_made)
        return result

    def _set_root(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            # allowed_hosts pinning (redirects never leave the site) needs https.
            raise _Abort(SignalFailureCode.UNSAFE_URL)
        self.root_host = parts.hostname.lower()
        self.site = site_key(self.root_host)
        # One host: the one whose robots.txt governs every fetch (robots.txt
        # is per host). Same-site URLs on the other variant are moved to it.
        self.allowed_hosts = frozenset({self.root_host})

    @property
    def _root_url(self) -> str:
        return f"https://{self.root_host}/"

    async def _load_robots(self) -> None:
        try:
            response = await self._get(f"https://{self.root_host}/robots.txt", None)
        except _Stop as stop:
            raise _Abort(stop.code) from stop
        if isinstance(response, SignalFailureCode) or response.status_code == 429:
            raise _Abort(SignalFailureCode.ROBOTS_UNAVAILABLE)
        if response.status_code >= 500:
            raise _Abort(SignalFailureCode.ROBOTS_UNAVAILABLE)
        if 400 <= response.status_code < 500:
            self.robots = RobotsPolicy.allow_all()
        elif response.is_success:
            self.robots = RobotsPolicy.parse(_decode(response.body))
        else:
            raise _Abort(SignalFailureCode.ROBOTS_UNAVAILABLE)

    async def _read_sources(self, candidates: list[_Source]) -> None:
        queue = deque(candidates)
        seen: set[str] = set()
        fetched = 0
        while queue:
            source = queue.popleft()
            if source.url in seen:
                continue
            seen.add(source.url)
            if source.kind is not None:
                self.sources_found += 1
            if fetched >= self.limits.max_sources:
                self._register(source, fetched=False)
                self._limit(SignalFailureCode.ITEM_LIMIT_REACHED)
                continue
            if not self._allowed(source.url):
                self._register(source, fetched=False)
                self.failures.append(SignalFailureCode.ROBOTS_DISALLOWED)
                continue
            if self.stop:
                self._register(source, fetched=False)
                continue
            fetched += 1
            try:
                outcome = await self._read_source(source, queue)
            except _Stop as stop:
                self._stopped(stop)
                self._register(source, fetched=False)
                continue
            self._register(source, fetched=True, outcome=outcome)
            if outcome is None and source.kind is not None:
                self.sources_read += 1
            elif outcome is not None:
                self.failures.append(outcome)

    async def _read_source(
        self, source: _Source, queue: deque[_Source]
    ) -> SignalFailureCode | None:
        response = self.prefetched.pop(source.url, None) or await self._get(
            source.url, _SOURCE_TYPES
        )
        if isinstance(response, SignalFailureCode):
            return response
        if not response.is_success:
            return failure_code_for_status(response.status_code)

        if looks_like_feed(response.body):
            try:
                # Parsing is CPU-bound: off the event loop, so a large
                # document cannot stall the worker's other tasks.
                feed = await asyncio.to_thread(
                    parse_feed,
                    response.body,
                    base_url=response.url,
                    max_entries=self.limits.max_items_per_source,
                )
            except FeedParseError:
                return SignalFailureCode.MALFORMED_CONTENT
            if source.kind is None or source.kind is SourceRegistryKind.INDEX_PAGE:
                source.kind = SourceRegistryKind.FEED
            header = robots_directives.from_header(response.robots_tags)
            if header & robots_directives.SKIP_DIRECTIVES:
                self.stats.items_skipped_by_directive += len(feed.entries)
                return None
            followable = not header & robots_directives.NOFOLLOW_DIRECTIVES
            self.entries.extend((entry, followable) for entry in feed.entries)
            return None

        page = await asyncio.to_thread(parse_article, _decode(response.body), url=response.url)
        directives = page.directives | robots_directives.from_header(response.robots_tags)
        if source.kind is None:  # the homepage: how the company names itself
            self.site_names.extend(page.site_names)
        if directives & robots_directives.NOFOLLOW_DIRECTIVES:
            # The page asks not to have its links followed: no feed links, no
            # article links from it.
            return (
                SignalFailureCode.MALFORMED_CONTENT
                if source.kind is SourceRegistryKind.FEED
                else None
            )
        queued = {queued_source.url for queued_source in queue}
        for link in page.feed_links:
            url = normalize(link)
            # A feed already known (e.g. from the registry) keeps its own
            # provenance; only new ones are added.
            url = _https(url)
            if self._on_site(url) and url not in queued:
                queue.appendleft(
                    _Source(url, SourceRegistryKind.FEED, SourceFoundVia.FEED_AUTODISCOVERY)
                )
        if source.kind is SourceRegistryKind.INDEX_PAGE:
            self.article_links.extend(self._listing_links(page.links, source.url))
        elif source.kind is SourceRegistryKind.FEED:
            return SignalFailureCode.MALFORMED_CONTENT  # a "feed" that is HTML
        return None

    def _listing_links(self, links: list[str], index_url: str) -> list[str]:
        """Article links on a listing page: same site, under the listing's
        path, not pagination/tag/author pages, no query strings."""
        prefix = urlsplit(index_url).path.rstrip("/") + "/"
        found: list[str] = []
        for link in links:
            url = normalize(link)
            parts = urlsplit(url)
            rest = parts.path[len(prefix) :] if parts.path.startswith(prefix) else ""
            if (
                not rest
                or parts.query
                or rest.startswith(_LISTING_NOISE)
                or _is_listing_path(rest)
                or not self._on_site(url)
                or _https(url) in found
            ):
                continue
            found.append(_https(url))
            if len(found) >= self.limits.max_items_per_source:
                self._limit(SignalFailureCode.ITEM_LIMIT_REACHED)
                break
        return found

    async def _read_items(self) -> None:
        now = self.provider._clock()
        plans: dict[str, _Plan] = {}
        for entry, followable in sorted(self.entries, key=lambda pair: _newest_first(pair[0])):
            url = _https(normalize(entry.link))
            if not self._on_site(url):
                self.stats.items_out_of_scope += 1
                continue
            plans.setdefault(url, _Plan(url, entry, followable))
        for url in self.article_links:
            plans.setdefault(url, _Plan(url))

        fetches = 0
        for plan in plans.values():
            if len(self.observed) + len(self.gone) >= self.limits.max_items:
                self._limit(SignalFailureCode.ITEM_LIMIT_REACHED)
                break
            self.stats.items_seen += 1
            listed = plan.entry
            published = plausible(listed.published_at, observed_at=now) if listed else None
            if published and published < now - self.limits.lookback:
                self.stats.items_out_of_window += 1
                continue
            # Fetch the page for a listing link (nothing else to go on) or an
            # undated feed entry (to find its date); otherwise the feed
            # entry is the observation.
            if (listed is None or published is None) and plan.followable:
                if fetches < self.limits.max_item_fetches and not self.stop:
                    fetches += 1
                    try:
                        if await self._observe_page(plan.url, listed):
                            continue
                    except _Stop as stop:
                        self._stopped(stop)
                        if listed is None:
                            continue
                elif listed is None:
                    self._limit(SignalFailureCode.ITEM_LIMIT_REACHED)
                    continue
            if listed is not None:
                self._observe_entry(plan.url, listed, published)

    async def _observe_page(self, url: str, entry: FeedEntry | None) -> bool:
        """True if the page settled the item (observed, gone or skipped);
        False to fall back to the feed entry."""
        if not self._allowed(url):
            self.stats.items_blocked_by_robots += 1
            return entry is None
        response = await self._get(url, _HTML_TYPES)
        observed_at = self.provider._clock()
        if isinstance(response, SignalFailureCode):
            self.failures.append(response)
            return entry is None
        if is_source_gone_status(response.status_code):
            self.gone.append(GoneObservation(FP, url, response.status_code, observed_at))
            return True
        if not response.is_success:
            self.failures.append(failure_code_for_status(response.status_code))
            return entry is None

        page = await asyncio.to_thread(parse_article, _decode(response.body), url=response.url)
        if (page.directives | robots_directives.from_header(response.robots_tags)) & (
            robots_directives.SKIP_DIRECTIVES
        ):
            self.stats.items_skipped_by_directive += 1
            return True
        final_url = normalize(response.url)
        canonical = normalize(page.canonical_url) if page.canonical_url else None
        identity_url = canonical if canonical and self._on_site(canonical) else final_url
        # The item needs a display title; a page without one may borrow its
        # feed entry's. That borrowed text is a label only: it is not page
        # content, so it is neither classified nor part of the revision.
        title = page.title or (entry.title if entry else None)
        if not title:
            self.stats.items_unclassified += 1
            return True
        published = page.published
        if published and not plausible(published.value, observed_at=observed_at):
            published = None
        if published is None and entry and entry.published_at:
            value = plausible(entry.published_at, observed_at=observed_at)
            published = PublishedAt(value, PublishedAtSource.FEED_PUBLISHED) if value else None
        if published and published.value < observed_at - self.limits.lookback:
            self.stats.items_out_of_window += 1
            return True
        revision = _hash("page", page.title, _iso(published), page.description, page.body_text)
        self._add(
            lambda: SourceItem(
                provider=FP,
                kind=SourceKind.WEB_PAGE,
                url=response.url[:2048],
                normalized_url=identity_url,
                publisher_host=urlsplit(response.url).hostname or self.root_host,
                title=title,
                observed_at=observed_at,
                revision_hash=revision,
                published_at=published,
            ),
            [
                TextBlock(EvidenceKind.TITLE, page.title or ""),
                TextBlock(EvidenceKind.SUMMARY, page.description or ""),
                TextBlock(EvidenceKind.BODY_TEXT, page.body_text),
            ],
            page.description,
            # Only a whole page can show a claim is gone from it.
            complete=not page.body_truncated,
        )
        return True

    def _observe_entry(self, url: str, entry: FeedEntry, published: datetime | None) -> None:
        observed_at = self.provider._clock()
        when = PublishedAt(published, PublishedAtSource.FEED_PUBLISHED) if published else None
        self._add(
            lambda: SourceItem(
                provider=FP,
                kind=SourceKind.FEED_ITEM,
                url=entry.link[:2048],
                normalized_url=url,
                publisher_host=urlsplit(entry.link).hostname or self.root_host,
                title=entry.title,
                observed_at=observed_at,
                revision_hash=_hash("feed", entry.title, url, _iso(when), entry.summary),
                published_at=when,
            ),
            [
                TextBlock(EvidenceKind.TITLE, entry.title),
                TextBlock(EvidenceKind.SUMMARY, entry.summary),
            ],
            entry.summary or None,
            # A feed entry is an excerpt of the article, never all of it: a
            # claim missing from it is not absent from the source.
            complete=False,
        )

    def _add(
        self,
        build: Callable[[], SourceItem],
        blocks: list[TextBlock],
        description: str | None,
        *,
        complete: bool,
    ) -> None:
        try:
            source = build()
        except InvalidSignalError:
            self.stats.items_invalid += 1  # e.g. a URL past the stored bound
            return
        if any(existing.source.source_key == source.source_key for existing in self.observed):
            return  # one observation per source item (e.g. two links, one canonical)
        self.observed.append(_Observed(source, blocks, description, complete))

    # --- classification and the batch ----------------------------------------------

    def _classify(self) -> list[ObservedItem]:
        aliases = CompanyAliases.build(self.site, self.site_names)
        items: list[ObservedItem] = []
        for observed in self.observed:
            source = observed.source
            result = classify(
                [block for block in observed.blocks if block.text],
                aliases=aliases,
                first_party=True,
                published_at=source.published_at,
            )
            if not result.claims:
                if result.participant_not_established:
                    self.stats.items_identity_not_established += 1
                else:
                    self.stats.items_unclassified += 1
            candidates: list[SignalCandidate] = []
            for claim in result.claims:
                try:
                    candidates.append(
                        SignalCandidate(
                            domain=self.request.domain,
                            signal_type=claim.signal_type,
                            identity=IdentityAssessment(
                                domain=self.request.domain,
                                publisher_relation=PublisherRelation.FIRST_PARTY,
                                participant_basis=claim.basis,
                                matched_alias=claim.matched_alias,
                                company_site=self.site,
                            ),
                            source=source,
                            title=source.title,
                            evidence=tuple(
                                EvidenceExcerpt(text, kind, rule, source.revision_hash)
                                for kind, text, rule in claim.excerpts
                            ),
                            claim_role=claim.role,
                            claim_subject=claim.claim_subject,
                            counterparty=claim.counterparty,
                            description=(
                                truncate(observed.description, MAX_DESCRIPTION_CHARS)[0]
                                if observed.description
                                else None
                            ),
                            event_date=claim.event_date,
                        )
                    )
                except InvalidSignalError:
                    self.stats.items_invalid += 1
            unique = {candidate.identity_key: candidate for candidate in candidates}
            self.stats.candidates += len(unique)
            items.append(
                ObservedItem(
                    source=source,
                    candidates=tuple(unique.values()),
                    classification_complete=observed.complete,
                )
            )
        return items

    def _finish(self) -> SignalBatch:
        if self.sources_found == 0 and not self.observed and not self.failures:
            return self._batch(ProviderOutcome.NO_SOURCES, None, items=())
        if self.sources_read == 0 and not self.observed:
            code = self.stop or (
                self.failures[0] if self.failures else SignalFailureCode.UNEXPECTED_ERROR
            )
            return self._batch(ProviderOutcome.FAILED, code, items=())
        items = tuple(self._classify())
        problem = self.stop or (self.failures[0] if self.failures else None)
        if problem is None and self.stats.limits_hit:
            problem = self.stats.limits_hit[0]
        outcome = ProviderOutcome.PARTIAL if problem else ProviderOutcome.SUCCEEDED
        return self._batch(outcome, problem, items=items)

    def _batch(
        self,
        outcome: ProviderOutcome,
        code: SignalFailureCode | None,
        *,
        items: tuple[ObservedItem, ...],
    ) -> SignalBatch:
        self.stats.requests_made = self.budget.requests_for_provider(FP)
        self.stats.sources_found = self.sources_found
        self.stats.sources_read = self.sources_read
        keeps_observations = outcome not in (ProviderOutcome.FAILED, ProviderOutcome.NO_SOURCES)
        return SignalBatch(
            domain=self.request.domain,
            provider=FP,
            outcome=outcome,
            started_at=self.started_at,
            failure_code=code,
            stats=self.stats,
            items=items,
            gone=tuple(self.gone) if keeps_observations else (),
            sources=tuple(self.registrations.values())
            if outcome is not ProviderOutcome.NO_SOURCES
            else (),
            company_identity=self._identity(),
        )

    def _identity(self) -> CompanyIdentity | None:
        """The site and the names it gives itself, if any were read (only
        from pages robots.txt allowed). GDELT queries by these names alone."""
        names = tuple(dict.fromkeys(name for name in self.site_names if 0 < len(name) <= 100))[:10]
        if not self.site or not names:
            return None
        return CompanyIdentity(site=self.site, names=names, observed_at=self.provider._clock())

    # --- helpers -------------------------------------------------------------------------

    async def _get(
        self, url: str, accept: tuple[str, ...] | None
    ) -> FetchedResponse | SignalFailureCode:
        scope = self.budget.scope(FP, self.site)
        try:
            return await asyncio.wait_for(
                self.fetcher.fetch(
                    self._at_root(url),
                    budget=scope,
                    accept_content_types=accept,
                    allowed_hosts=self.allowed_hosts,
                    # robots.txt applies to every hop, not just the first URL.
                    allow_redirect=self._redirect_allowed if self.robots is not None else None,
                ),
                timeout=scope.remaining_time(),
            )
        except SignalBudgetExceededError as exc:
            raise _Stop(exc.code) from exc
        except TimeoutError as exc:
            raise _Stop(SignalFailureCode.DEADLINE_EXCEEDED) from exc
        except FetchError as exc:
            return failure_code_for_fetch(exc.reason)

    def _at_root(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.hostname and parts.hostname.lower() != self.root_host and self._on_site(url):
            return parts._replace(netloc=self.root_host).geturl()
        return url

    def _redirect_allowed(self, url: str) -> bool:
        if self._allowed(url):
            return True
        self.stats.items_blocked_by_robots += 1
        return False

    def _on_site(self, url: str) -> bool:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and site_key(parts.hostname or "") == self.site

    def _allowed(self, url: str) -> bool:
        assert self.robots is not None
        parts = urlsplit(url)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        return self.robots.is_allowed(path)

    def _register(
        self, source: _Source, *, fetched: bool, outcome: SignalFailureCode | None = None
    ) -> None:
        if source.kind is None:
            return  # the homepage is how sources are found, not a source
        registration = SourceRegistration(
            normalized_url=source.url,
            kind=source.kind,
            site=self.site,
            found_via=source.found_via,
            observed_at=self.provider._clock(),
            fetched=fetched,
            fetch_outcome=outcome if fetched else None,
        )
        self.registrations[registration.source_key] = registration

    def _limit(self, code: SignalFailureCode) -> None:
        if code not in self.stats.limits_hit:
            self.stats.limits_hit.append(code)


def _is_listing_path(rest: str) -> bool:
    """Every segment a listing word or a number (a year archive): another
    listing, not an article."""
    segments = [segment for segment in rest.lower().split("/") if segment]
    return bool(segments) and all(
        segment in _LISTING_SEGMENTS or segment.isdigit() for segment in segments
    )


def _https(url: str) -> str:
    """Same-site http links are fetched (and identified) over https: host
    pinning, which keeps redirects on the site, requires it."""
    return "https" + url[4:] if url.startswith("http://") else url


def _newest_first(entry: FeedEntry) -> tuple[int, float]:
    if entry.published_at is None:
        return (1, 0.0)
    return (0, -entry.published_at.timestamp())


def _iso(published: PublishedAt | None) -> str | None:
    return published.value.isoformat() if published else None


def _hash(*parts: str | None) -> str:
    """Revision identity: the extracted content, not the raw bytes - so
    cache-busters and CSRF tokens in a page do not make a new revision."""
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _decode(body: bytes) -> str:
    return body.decode("utf-8", errors="replace")
