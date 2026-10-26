"""Orchestrates the website discovery pipeline. The one place that calls
SafeFetcher directly for the homepage/robots/sitemap sources and wires the
discovery components together - everything downstream (job, API) goes
through this service, never the individual components.

Root resolution strictly precedes robots/sitemap work: robots.txt and the
sitemap fallback are only ever derived from the final, post-redirect
canonical root, never a pre-redirect host. If the canonical site moved
(redirected) to a different host than the one the caller supplied, robots
and sitemap fetches target the *new* host."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from app.discovery import classifier, homepage_parser, locale_filter, robots_parser, selector
from app.discovery.prioritizer import priority_for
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
_ROBOTS_CONTENT_TYPES = ("text/plain",)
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

        try:
            root_url, html = await self._fetch_homepage(domain, fetcher, budget)
        except (FetchError, BudgetExceededError) as exc:
            logger.error(
                "website_discovery.failed",
                extra={"extra_fields": {"domain": domain, "reason": exc.reason.value}},
            )
            await fetcher.aclose()
            raise DiscoveryFatalError(exc.reason, exc.message) from exc

        root_hostname = urlsplit(root_url).hostname or domain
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

        sitemap_urls = await self._discover_sitemap_urls(root_url, fetcher, budget, warnings, stats)

        await self._process_sitemaps(
            sitemap_urls,
            depth=1,
            fetcher=fetcher,
            budget=budget,
            root_hostname=root_hostname,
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

    async def _fetch_homepage(
        self, domain: str, fetcher: SafeFetcher, budget: DiscoveryBudget
    ) -> tuple[str, str]:
        initial_url = f"https://{domain}"
        response = await fetcher.fetch(
            initial_url, budget=budget, accept_content_types=_HTML_CONTENT_TYPES
        )
        if not response.is_success:
            raise FetchError(
                DiscoveryFailureReason.UNSUPPORTED_CONTENT,
                f"homepage fetch for {domain} returned status {response.status_code}",
            )
        return response.url, response.body.decode("utf-8", errors="replace")

    async def _discover_sitemap_urls(
        self,
        root_url: str,
        fetcher: SafeFetcher,
        budget: DiscoveryBudget,
        warnings: list[DiscoveryWarning],
        stats: DiscoveryStats,
    ) -> list[str]:
        """Only called after the canonical root is established - robots.txt
        and the /sitemap.xml fallback are always resolved relative to
        root_url, the post-redirect host."""
        robots_url = resolve(root_url, "/robots.txt")
        declared: list[str] = []
        try:
            response = await fetcher.fetch(
                robots_url, budget=budget, accept_content_types=_ROBOTS_CONTENT_TYPES
            )
            if response.is_success:
                robots_text = response.body.decode("utf-8", errors="replace")
                declared = robots_parser.extract_sitemap_urls(robots_text, base_url=root_url)
                logger.info(
                    "website_discovery.robots_fetched",
                    extra={
                        "extra_fields": {
                            "root_url": root_url,
                            "sitemaps_declared": len(declared),
                        }
                    },
                )
            elif response.status_code != 404:
                # 404 means the site simply has no robots.txt - normal, not
                # a warning. Any other non-2xx (5xx, 403, ...) is worth
                # surfacing.
                warnings.append(
                    DiscoveryWarning(
                        code=DiscoveryFailureReason.UNSUPPORTED_CONTENT,
                        message=f"robots.txt returned status {response.status_code}",
                        source=DiscoverySource.ROBOTS,
                        url=robots_url,
                    )
                )
        except (FetchError, BudgetExceededError) as exc:
            warnings.append(
                DiscoveryWarning(
                    code=exc.reason,
                    message="robots.txt unavailable or malformed, continuing without it",
                    source=DiscoverySource.ROBOTS,
                    url=robots_url,
                )
            )

        if declared:
            logger.info(
                "website_discovery.sitemap_discovered",
                extra={"extra_fields": {"root_url": root_url, "source": "robots"}},
            )
            return declared

        fallback_url = resolve(root_url, "/sitemap.xml")
        logger.info(
            "website_discovery.sitemap_discovered",
            extra={"extra_fields": {"root_url": root_url, "source": "fallback"}},
        )
        return [fallback_url]

    async def _process_sitemaps(
        self,
        sitemap_urls: list[str],
        *,
        depth: int,
        fetcher: SafeFetcher,
        budget: DiscoveryBudget,
        root_hostname: str,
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
        candidates: dict[str, DiscoveredPage],
        warnings: list[DiscoveryWarning],
        stats: DiscoveryStats,
    ) -> list[str]:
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
