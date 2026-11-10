"""Orchestrates bounded, concurrent, depth-limited fetching of CrawlTargets.
The only app/crawl/* module calling SafeFetcher directly - nothing outside
app/net/ should need httpx/httpcore directly, and this module only uses
httpx.URL for inert host/path parsing, never to issue a request itself.

Concurrency design: a FIXED-SIZE worker pool (exactly policy.max_concurrency
coroutines, created once per crawl) consuming from a bounded asyncio.Queue,
not asyncio.Semaphore + asyncio.gather over the full frontier. The latter
pattern still eagerly creates one asyncio Task per queued target regardless
of the semaphore - unbounded if the frontier is large (e.g. hundreds of
second-hop links extracted from one page). The fixed worker pool keeps both
the number of concurrently-running fetches AND the number of scheduled
asyncio Tasks bounded independently of how many targets exist at any point."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime

import httpx

from app.discovery import classifier, homepage_parser
from app.discovery.prioritizer import priority_for
from app.discovery.robots_policy import MAX_CRAWL_DELAY_SECONDS, RobotsPolicy
from app.discovery.scope_policy import classify_scope
from app.discovery.url_normalizer import normalize, resolve
from app.domain.budget import CrawlBudget, CrawlBudgetExceededError
from app.domain.website_crawl import (
    CrawlFailureReason,
    CrawlPolicy,
    CrawlProvenance,
    CrawlStats,
    CrawlTarget,
    CrawlWarning,
    FetchedDocument,
)
from app.domain.website_discovery import SiteScope
from app.net.fetcher import FetchError, SafeFetcher

logger = logging.getLogger(__name__)

_HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")

# A per-worker-slot multiple for queue capacity - bounds memory for a huge
# target list without making producers wait on every single put.
_QUEUE_CAPACITY_MULTIPLIER = 4

# prioritizer.sort_key's tie-break table is keyed on DiscoverySource
# (discovery's own provenance), not CrawlProvenance - second-hop targets
# are CrawlTargets built here directly, so they need their own, smaller
# tie-break table over CrawlProvenance. A page found via a direct seed
# outranks one found by following a link deeper into the crawl.
_CRAWL_SOURCE_RANK: dict[CrawlProvenance, int] = {
    CrawlProvenance.DISCOVERY_SEED: 0,
    CrawlProvenance.CRAWLED_PAGE: 1,
}


def _crawl_sort_key(
    *, priority: int, discovered_via: CrawlProvenance, url: str
) -> tuple[int, int, str]:
    return (-priority, _CRAWL_SOURCE_RANK[discovered_via], url)


class ControlledCrawler:
    def __init__(
        self,
        *,
        policy: CrawlPolicy,
        root_url: str,
        root_hostname: str,
        fetcher: SafeFetcher,
        budget: CrawlBudget,
    ) -> None:
        self._policy = policy
        self._root_url = root_url
        self._root_hostname = root_hostname
        self._fetcher = fetcher
        self._budget = budget
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}
        self._last_request_at: dict[str, float] = {}
        self._robots: RobotsPolicy | None = None
        self._crawl_delay: float | None = None

    @property
    def robots(self) -> RobotsPolicy:
        """The site's robots policy, loaded by crawl() (also for no seeds)."""
        if self._robots is None:
            raise RuntimeError("robots policy not loaded: call crawl() first")
        return self._robots

    async def crawl(
        self, seeds: list[CrawlTarget]
    ) -> tuple[list[FetchedDocument], CrawlStats, list[CrawlWarning]]:
        stats = CrawlStats(planned_pages=len(seeds))
        warnings: list[CrawlWarning] = []
        if self._robots is None:  # once per crawler, however many crawl() calls
            self._robots = await self._load_robots_policy(warnings)

        fetched: list[FetchedDocument] = []
        seen_normalized: set[str] = {t.normalized_url for t in seeds}

        frontier = seeds
        depth = 0
        while frontier:
            batch = await self._fetch_batch(frontier, stats=stats, warnings=warnings)
            fetched.extend(batch)

            if depth >= self._policy.max_depth:
                break

            frontier = self._extract_second_hop_targets(
                batch, seen_normalized=seen_normalized, depth=depth + 1, stats=stats
            )
            depth += 1

        return fetched, stats, warnings

    async def _load_robots_policy(self, warnings: list[CrawlWarning]) -> RobotsPolicy:
        if not self._policy.respect_robots:
            return RobotsPolicy.allow_all()

        robots_url = resolve(self._root_url, "/robots.txt")
        try:
            # No content-type filter: a 2xx robots.txt served as HTML still
            # has to be read (it parses to no rules), not treated as a failure.
            response = await self._fetcher.fetch(robots_url, budget=self._budget)
        except FetchError as exc:
            policy = RobotsPolicy.for_fetch_failure(exc.reason)
        except CrawlBudgetExceededError:
            policy = RobotsPolicy.disallow_all()
        else:
            self._last_request_at[self._host_of(robots_url)] = time.monotonic()
            policy = RobotsPolicy.from_response(response.status_code, response.body)

        if policy.unreachable:
            warnings.append(
                CrawlWarning(
                    code=CrawlFailureReason.ROBOTS_DISALLOWED,
                    message="robots.txt unreachable, site not crawled (RFC 9309)",
                    url=robots_url,
                )
            )
            return policy

        delay = policy.crawl_delay
        if delay is not None and delay > MAX_CRAWL_DELAY_SECONDS:
            warnings.append(
                CrawlWarning(
                    code=CrawlFailureReason.ROBOTS_DISALLOWED,
                    message=(
                        f"robots.txt asks for a {delay:g}s Crawl-delay, above the "
                        f"{MAX_CRAWL_DELAY_SECONDS:g}s this crawler waits; site not crawled"
                    ),
                    url=robots_url,
                )
            )
            return RobotsPolicy.disallow_all()
        self._crawl_delay = delay
        return policy

    async def _fetch_batch(
        self, targets: list[CrawlTarget], *, stats: CrawlStats, warnings: list[CrawlWarning]
    ) -> list[FetchedDocument]:
        queue: asyncio.Queue[CrawlTarget | None] = asyncio.Queue(
            maxsize=self._policy.max_concurrency * _QUEUE_CAPACITY_MULTIPLIER
        )
        results: list[FetchedDocument] = []
        results_lock = asyncio.Lock()

        worker_count = max(1, min(self._policy.max_concurrency, len(targets)))

        async def worker() -> None:
            while True:
                target = await queue.get()
                try:
                    if target is None:
                        return
                    doc = await self._fetch_target(target, stats=stats, warnings=warnings)
                    if doc is not None:
                        async with results_lock:
                            results.append(doc)
                finally:
                    queue.task_done()

        workers = [asyncio.create_task(worker()) for _ in range(worker_count)]

        async def produce() -> None:
            for target in targets:
                await queue.put(target)
            for _ in range(worker_count):
                await queue.put(None)

        await asyncio.gather(produce(), *workers)
        return results

    async def _fetch_target(
        self, target: CrawlTarget, *, stats: CrawlStats, warnings: list[CrawlWarning]
    ) -> FetchedDocument | None:
        stats.attempted_pages += 1

        if target.scope != SiteScope.ROOT_SITE:
            stats.blocked_by_scope += 1
            return None

        path = httpx.URL(target.normalized_url).path or "/"
        assert self._robots is not None
        if not self._robots.is_allowed(path):
            stats.blocked_by_robots += 1
            warnings.append(
                CrawlWarning(
                    code=CrawlFailureReason.ROBOTS_DISALLOWED,
                    message="disallowed by robots.txt",
                    url=target.url,
                )
            )
            return None

        host = self._host_of(target.url)
        host_semaphore = self._host_semaphores.setdefault(
            host,
            asyncio.Semaphore(1 if self._crawl_delay else self._policy.per_host_concurrency),
        )

        try:
            async with host_semaphore:
                await self._wait_for_crawl_delay(host)
                self._budget.consume_page()
                try:
                    response = await asyncio.wait_for(
                        self._fetcher.fetch(
                            target.url,
                            budget=self._budget,
                            accept_content_types=_HTML_CONTENT_TYPES,
                        ),
                        timeout=self._policy.per_page_timeout_seconds,
                    )
                finally:
                    self._last_request_at[host] = time.monotonic()
        except (FetchError, CrawlBudgetExceededError, TimeoutError) as exc:
            stats.failed_pages += 1
            warnings.append(
                CrawlWarning(code=CrawlFailureReason.FETCH_FAILED, message=str(exc), url=target.url)
            )
            if isinstance(exc, CrawlBudgetExceededError):
                stats.limits_hit.append(exc.reason)
            return None

        if not response.is_success:
            stats.failed_pages += 1
            return None

        stats.fetched_pages += 1
        stats.total_raw_bytes += response.raw_size_bytes
        return FetchedDocument(
            url=target.url,
            final_url=response.url,
            normalized_url=target.normalized_url,
            status_code=response.status_code,
            content_type=response.content_type,
            raw_body=response.body,
            raw_size_bytes=response.raw_size_bytes,
            etag=response.etag,
            last_modified=response.last_modified,
            fetched_at=datetime.now(UTC),
            depth=target.depth,
            page_type=target.page_type,
            parent_url=target.parent_url,
        )

    def _extract_second_hop_targets(
        self,
        fetched: list[FetchedDocument],
        *,
        seen_normalized: set[str],
        depth: int,
        stats: CrawlStats,
    ) -> list[CrawlTarget]:
        candidates: list[CrawlTarget] = []
        # Official pages' links first, editorial pages' last: the candidate
        # cap is first come, first served, and one article index linking a
        # hundred posts must not use it up before the homepage's links are
        # seen. Also makes the scan independent of fetch completion order.
        ordered_docs = sorted(
            fetched,
            key=lambda d: (
                classifier.editorial_type(d.final_url) is not None,
                -priority_for(d.page_type),
                d.final_url,
            ),
        )
        for doc in ordered_docs:
            if doc.content_type is None or "html" not in doc.content_type:
                continue
            html = doc.raw_body.decode("utf-8", errors="replace")
            for link in homepage_parser.extract_links(html, doc.final_url):
                try:
                    normalized_url = normalize(link.url)
                except Exception:  # noqa: BLE001 - a malformed URL is just skipped
                    continue
                if normalized_url in seen_normalized:
                    stats.duplicate_urls += 1
                    continue
                seen_normalized.add(normalized_url)

                scope = classify_scope(normalized_url, root_hostname=self._root_hostname)
                if scope != SiteScope.ROOT_SITE:
                    stats.blocked_by_scope += 1
                    continue

                page_type = classifier.classify(normalized_url, anchor_text=link.anchor_text)
                candidates.append(
                    CrawlTarget(
                        url=link.url,
                        normalized_url=normalized_url,
                        page_type=page_type,
                        priority=priority_for(page_type),
                        discovered_via=CrawlProvenance.CRAWLED_PAGE,
                        scope=scope,
                        depth=depth,
                        parent_url=doc.final_url,
                    )
                )
                if len(candidates) >= self._policy.second_hop_max_candidates:
                    break
            if len(candidates) >= self._policy.second_hop_max_candidates:
                break

        stats.second_hop_candidates += len(candidates)

        ordered = sorted(
            candidates,
            key=lambda t: _crawl_sort_key(
                priority=t.priority, discovered_via=t.discovered_via, url=t.url
            ),
        )
        selected = ordered[: self._policy.second_hop_max_selected]
        stats.second_hop_selected += len(selected)
        return selected

    async def _wait_for_crawl_delay(self, host: str) -> None:
        """Called holding the host's semaphore, which is size 1 whenever a
        delay applies, so requests to a host are serial and spaced."""
        if self._crawl_delay is None:
            return
        last = self._last_request_at.get(host)
        if last is None:
            return
        wait = last + self._crawl_delay - time.monotonic()
        if wait > 0:
            # Never sleep past the crawl deadline; consume_page then reports it.
            await asyncio.sleep(min(wait, max(self._budget.remaining_time(), 0.0)))

    @staticmethod
    def _host_of(url: str) -> str:
        return httpx.URL(url).host
