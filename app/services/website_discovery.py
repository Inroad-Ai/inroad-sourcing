"""Orchestrates the website discovery pipeline. The one place that calls
SafeFetcher directly for the homepage/robots/sitemap sources and wires the
discovery components together - everything downstream (job, API) goes
through this service, never the individual components.

robots.txt comes first (RFC 9309): the requested domain's robots.txt is
read before its homepage, and a redirect hop on that host must be allowed
by it. If the homepage lands on a different host, that host's robots.txt is
read next and must allow the landing page, and it is the one that governs
the sitemap fetches. When robots.txt is unreachable (5xx, 429, network
error) or disallows the homepage, nothing else is fetched and the result is
the root URL alone, with a warning: a blocked site is a low-yield outcome,
not a failure (the crawl then blocks the root the same way). Sitemaps
on the root host are skipped when robots.txt disallows them; a sitemap
declared on another host is fetched as before (its robots.txt is not read)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import NoReturn
from urllib.parse import urlsplit

import httpx

from app.discovery import classifier, homepage_parser, locale_filter, robots_parser, selector
from app.discovery.prioritizer import priority_for
from app.discovery.robots_policy import RobotsPolicy
from app.discovery.scope_policy import classify_scope
from app.discovery.sitemap_parser import SitemapParseError, parse_sitemap_xml
from app.discovery.url_normalizer import normalize, resolve
from app.domain.budget import BudgetExceededError, DiscoveryBudget
from app.domain.website_discovery import (
    DEFAULT_POLICY,
    DiscoveredPage,
    DiscoveryFailureReason,
    DiscoveryFatalError,
    DiscoveryPolicy,
    DiscoverySource,
    DiscoveryStats,
    DiscoveryWarning,
    WebsiteDiscoveryResult,
)
from app.net.fetcher import FetchError, SafeFetcher

logger = logging.getLogger(__name__)

_SITEMAP_CONTENT_TYPES = ("application/xml", "text/xml", "application/x-gzip", "application/gzip")
_HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")


class WebsiteDiscoveryService:
    def __init__(
        self,
        *,
        policy: DiscoveryPolicy = DEFAULT_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._policy = policy
        self._transport = transport

    async def discover(self, domain: str) -> WebsiteDiscoveryResult:
        budget = DiscoveryBudget(self._policy)
        stats = DiscoveryStats()
        warnings: list[DiscoveryWarning] = []
        fetcher = SafeFetcher(self._policy, transport=self._transport)

        logger.info("website_discovery.started", extra={"extra_fields": {"domain": domain}})

        root_url = f"https://{domain}/"
        refused_hops: list[str] = []
        try:
            robots, robots_text = await self._read_robots(root_url, fetcher, budget, warnings)
            blocked = self._robots_block(robots, root_url)
            if blocked is None:
                root_url, html = await self._fetch_homepage(
                    domain, fetcher, budget, robots, refused_hops
                )
                if (urlsplit(root_url).hostname or domain).lower() != domain.lower():
                    robots, robots_text = await self._read_robots(
                        root_url, fetcher, budget, warnings
                    )
                    blocked = self._robots_block(robots, root_url)
        except FetchError as exc:
            if exc.reason != DiscoveryFailureReason.REDIRECT_REJECTED or not refused_hops:
                await self._fail(domain, fetcher, exc)
            blocked = DiscoveryWarning(
                code=DiscoveryFailureReason.ROBOTS_DISALLOWED,
                message="the homepage redirects to a page robots.txt disallows",
                source=DiscoverySource.ROBOTS,
                url=refused_hops[0],
            )
        except BudgetExceededError as exc:
            await self._fail(domain, fetcher, exc)

        root_hostname = urlsplit(root_url).hostname or domain
        if blocked is not None:
            await fetcher.aclose()
            return self._blocked_result(
                domain, root_url, root_hostname, blocked, warnings, stats, budget
            )

        logger.info(
            "website_discovery.homepage_fetched",
            extra={"extra_fields": {"domain": domain, "root_url": root_url}},
        )

        candidates: dict[str, DiscoveredPage] = {}
        title = homepage_parser.extract_title(html)
        self._add_candidate(
            candidates,
            url=root_url,
            root_hostname=root_hostname,
            discovered_via=DiscoverySource.ROOT,
            title=title,
            anchor_text=None,
            stats=stats,
        )

        homepage_links = homepage_parser.extract_links(html, root_url)
        stats.homepage_links_seen = len(homepage_links)
        for link in homepage_links:
            self._add_candidate(
                candidates,
                url=link.url,
                root_hostname=root_hostname,
                discovered_via=DiscoverySource.HOMEPAGE,
                title=None,
                anchor_text=link.anchor_text,
                stats=stats,
            )

        sitemap_urls = self._sitemap_urls(root_url, robots_text)

        await self._process_sitemaps(
            sitemap_urls,
            depth=1,
            fetcher=fetcher,
            budget=budget,
            root_hostname=root_hostname,
            robots=robots,
            candidates=candidates,
            warnings=warnings,
            stats=stats,
        )

        await fetcher.aclose()

        stats.requests_made = budget.requests_made
        stats.candidates_found = len(candidates)
        pages = list(candidates.values())
        # Drop non-English locale duplicates (/de/..., /fr/...) on
        # English-default sites so crawl slots go to distinct English pages.
        site_default_english = locale_filter.site_defaults_to_english(
            homepage_parser.extract_language(html)
        )
        pages, dropped = locale_filter.english_only(
            pages, site_default_english=site_default_english
        )
        stats.non_english_pages_dropped = dropped
        selected = selector.select(pages, max_selected=self._policy.max_selected_pages)
        stats.pages_selected = len(selected)

        logger.info(
            "website_discovery.completed",
            extra={
                "extra_fields": {
                    "domain": domain,
                    "candidates_found": stats.candidates_found,
                    "non_english_pages_dropped": stats.non_english_pages_dropped,
                    "pages_selected": stats.pages_selected,
                    "warnings": len(warnings),
                }
            },
        )

        return WebsiteDiscoveryResult(
            domain=domain,
            root_url=root_url,
            pages=selected,
            discovered_at=datetime.now(UTC),
            stats=stats,
            warnings=warnings,
        )

    async def _fail(
        self, domain: str, fetcher: SafeFetcher, exc: FetchError | BudgetExceededError
    ) -> NoReturn:
        logger.error(
            "website_discovery.failed",
            extra={"extra_fields": {"domain": domain, "reason": exc.reason.value}},
        )
        await fetcher.aclose()
        raise DiscoveryFatalError(exc.reason, exc.message) from exc

    async def _fetch_homepage(
        self,
        domain: str,
        fetcher: SafeFetcher,
        budget: DiscoveryBudget,
        robots: RobotsPolicy,
        refused_hops: list[str],
    ) -> tuple[str, str]:
        initial_url = f"https://{domain}"

        def hop_allowed(url: str) -> bool:
            # Another host's robots.txt is read once the homepage lands there.
            parts = urlsplit(url)
            if (parts.hostname or "").lower() != domain.lower():
                return True
            if robots.is_allowed(parts.path or "/"):
                return True
            refused_hops.append(url)
            return False

        response = await fetcher.fetch(
            initial_url,
            budget=budget,
            accept_content_types=_HTML_CONTENT_TYPES,
            allow_redirect=hop_allowed,
        )
        if not response.is_success:
            raise FetchError(
                DiscoveryFailureReason.UNSUPPORTED_CONTENT,
                f"homepage fetch for {domain} returned status {response.status_code}",
            )
        return response.url, response.body.decode("utf-8", errors="replace")

    async def _read_robots(
        self,
        base_url: str,
        fetcher: SafeFetcher,
        budget: DiscoveryBudget,
        warnings: list[DiscoveryWarning],
    ) -> tuple[RobotsPolicy, str | None]:
        """The host's robots policy, and its text when there is one (for
        Sitemap: lines). Never raises; an unreachable robots.txt comes back
        as a policy that disallows everything."""
        robots_url = resolve(base_url, "/robots.txt")
        try:
            # No content-type filter: a 2xx served as HTML still counts as read.
            response = await fetcher.fetch(robots_url, budget=budget)
        except (FetchError, BudgetExceededError) as exc:
            warnings.append(
                DiscoveryWarning(
                    code=exc.reason,
                    message="robots.txt unavailable",
                    source=DiscoverySource.ROBOTS,
                    url=robots_url,
                )
            )
            if isinstance(exc, FetchError):
                return RobotsPolicy.for_fetch_failure(exc.reason), None
            return RobotsPolicy.disallow_all(), None

        if response.status_code not in (200, 404) and not response.is_success:
            # 404 means the site simply has no robots.txt - normal, not a warning.
            warnings.append(
                DiscoveryWarning(
                    code=DiscoveryFailureReason.UNSUPPORTED_CONTENT,
                    message=f"robots.txt returned status {response.status_code}",
                    source=DiscoverySource.ROBOTS,
                    url=robots_url,
                )
            )
        policy = RobotsPolicy.from_response(response.status_code, response.body)
        if not response.is_success:
            return policy, None
        logger.info("website_discovery.robots_fetched", extra={"extra_fields": {"url": robots_url}})
        return policy, response.body.decode("utf-8", errors="replace")

    @staticmethod
    def _robots_block(robots: RobotsPolicy, page_url: str) -> DiscoveryWarning | None:
        """Why robots.txt stops discovery before `page_url`, or None."""
        if robots.unreachable:
            return DiscoveryWarning(
                code=DiscoveryFailureReason.ROBOTS_UNAVAILABLE,
                message="robots.txt unreachable; nothing on the site is fetched (RFC 9309)",
                source=DiscoverySource.ROBOTS,
                url=resolve(page_url, "/robots.txt"),
            )
        if not robots.is_allowed(urlsplit(page_url).path or "/"):
            return DiscoveryWarning(
                code=DiscoveryFailureReason.ROBOTS_DISALLOWED,
                message="robots.txt disallows the homepage; nothing on the site is fetched",
                source=DiscoverySource.ROBOTS,
                url=page_url,
            )
        return None

    def _blocked_result(
        self,
        domain: str,
        root_url: str,
        root_hostname: str,
        blocked: DiscoveryWarning,
        warnings: list[DiscoveryWarning],
        stats: DiscoveryStats,
        budget: DiscoveryBudget,
    ) -> WebsiteDiscoveryResult:
        """The root URL alone, unfetched, so the run still has its site."""
        warnings.append(blocked)
        candidates: dict[str, DiscoveredPage] = {}
        self._add_candidate(
            candidates,
            url=root_url,
            root_hostname=root_hostname,
            discovered_via=DiscoverySource.ROOT,
            title=None,
            anchor_text=None,
            stats=stats,
        )
        stats.requests_made = budget.requests_made
        stats.candidates_found = len(candidates)
        pages = selector.select(
            list(candidates.values()), max_selected=self._policy.max_selected_pages
        )
        stats.pages_selected = len(pages)
        logger.info(
            "website_discovery.blocked_by_robots",
            extra={"extra_fields": {"domain": domain, "reason": blocked.code.value}},
        )
        return WebsiteDiscoveryResult(
            domain=domain,
            root_url=root_url,
            pages=pages,
            discovered_at=datetime.now(UTC),
            stats=stats,
            warnings=warnings,
        )

    @staticmethod
    def _sitemap_urls(root_url: str, robots_text: str | None) -> list[str]:
        """robots.txt's Sitemap: declarations, resolved against root_url, or
        the /sitemap.xml fallback guess when it declares none."""
        declared = (
            robots_parser.extract_sitemap_urls(robots_text, base_url=root_url)
            if robots_text
            else []
        )
        source = "robots" if declared else "fallback"
        logger.info(
            "website_discovery.sitemap_discovered",
            extra={"extra_fields": {"root_url": root_url, "source": source}},
        )
        return declared or [resolve(root_url, "/sitemap.xml")]

    async def _process_sitemaps(
        self,
        sitemap_urls: list[str],
        *,
        depth: int,
        fetcher: SafeFetcher,
        budget: DiscoveryBudget,
        root_hostname: str,
        robots: RobotsPolicy,
        candidates: dict[str, DiscoveredPage],
        warnings: list[DiscoveryWarning],
        stats: DiscoveryStats,
    ) -> None:
        semaphore = asyncio.Semaphore(self._policy.max_concurrent_sitemap_fetches)

        async def process_one(sitemap_url: str) -> list[str]:
            async with semaphore:
                return await self._process_one_sitemap(
                    sitemap_url,
                    depth=depth,
                    fetcher=fetcher,
                    budget=budget,
                    root_hostname=root_hostname,
                    robots=robots,
                    candidates=candidates,
                    warnings=warnings,
                    stats=stats,
                )

        results = await asyncio.gather(*(process_one(url) for url in sitemap_urls))
        nested_index_urls = [url for child_urls in results for url in child_urls]

        if nested_index_urls:
            await self._process_sitemaps(
                nested_index_urls,
                depth=depth + 1,
                fetcher=fetcher,
                budget=budget,
                root_hostname=root_hostname,
                robots=robots,
                candidates=candidates,
                warnings=warnings,
                stats=stats,
            )

    async def _process_one_sitemap(
        self,
        sitemap_url: str,
        *,
        depth: int,
        fetcher: SafeFetcher,
        budget: DiscoveryBudget,
        root_hostname: str,
        robots: RobotsPolicy,
        candidates: dict[str, DiscoveredPage],
        warnings: list[DiscoveryWarning],
        stats: DiscoveryStats,
    ) -> list[str]:
        parts = urlsplit(sitemap_url)
        if (parts.hostname or "").lower() == root_hostname.lower() and not robots.is_allowed(
            parts.path or "/"
        ):
            warnings.append(
                DiscoveryWarning(
                    code=DiscoveryFailureReason.ROBOTS_DISALLOWED,
                    message="sitemap disallowed by robots.txt, skipping",
                    source=DiscoverySource.SITEMAP,
                    url=sitemap_url,
                )
            )
            return []

        try:
            budget.consume_sitemap(depth=depth)
        except BudgetExceededError as exc:
            warnings.append(DiscoveryWarning(code=exc.reason, message=exc.message, url=sitemap_url))
            stats.limits_hit.append(exc.reason)
            return []

        try:
            response = await fetcher.fetch(
                sitemap_url, budget=budget, accept_content_types=_SITEMAP_CONTENT_TYPES
            )
            if response.status_code == 404:
                # Most commonly the /sitemap.xml fallback guess, which is
                # legitimately absent on plenty of sites - not a warning.
                return []
            stats.sitemaps_seen += 1
            parsed = parse_sitemap_xml(response.body)
        except (FetchError, BudgetExceededError, SitemapParseError) as exc:
            warnings.append(
                DiscoveryWarning(
                    code=exc.reason,
                    message="sitemap unavailable or malformed, skipping",
                    source=DiscoverySource.SITEMAP,
                    url=sitemap_url,
                )
            )
            if isinstance(exc, BudgetExceededError):
                stats.limits_hit.append(exc.reason)
            return []

        if parsed.sitemap_index_urls:
            return parsed.sitemap_index_urls

        for url in parsed.url_entries:
            try:
                budget.consume_url_examination()
            except BudgetExceededError as exc:
                warnings.append(
                    DiscoveryWarning(code=exc.reason, message=exc.message, url=sitemap_url)
                )
                stats.limits_hit.append(exc.reason)
                break
            stats.sitemap_urls_examined += 1
            self._add_candidate(
                candidates,
                url=url,
                root_hostname=root_hostname,
                discovered_via=DiscoverySource.SITEMAP,
                title=None,
                anchor_text=None,
                stats=stats,
            )
            if len(candidates) >= self._policy.max_candidates:
                stats.limits_hit.append(DiscoveryFailureReason.SITEMAP_LIMIT_REACHED)
                break

        return []

    def _add_candidate(
        self,
        candidates: dict[str, DiscoveredPage],
        *,
        url: str,
        root_hostname: str,
        discovered_via: DiscoverySource,
        title: str | None,
        anchor_text: str | None,
        stats: DiscoveryStats,
    ) -> None:
        try:
            normalized = normalize(url)
        except Exception:  # noqa: BLE001 - a malformed URL is just skipped, not fatal
            return

        if normalized in candidates:
            stats.duplicates_removed += 1
            return

        scope = classify_scope(normalized, root_hostname=root_hostname)
        page_type = classifier.classify(normalized, anchor_text=anchor_text, title=title)

        candidates[normalized] = DiscoveredPage(
            url=url,
            normalized_url=normalized,
            page_type=page_type,
            priority=priority_for(page_type),
            discovered_via=discovered_via,
            scope=scope,
            title=title,
            anchor_text=anchor_text,
        )
