"""Reads every shortlisted customer's own website once: the page we found,
and for a business one more page (about, services or team). Our own fetcher
reads it for free, robots.txt first. Olostep reads only a page that answered
with almost no text, because it needs a browser (the same rule as
app/crawl/source_gaps.py): never a dead site, and never one that refused us.
No model is used here."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import asdict, replace
from typing import Protocol
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from app.discovery.robots_policy import RobotsPolicy
from app.domain.budget import JobBoardBudget
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, JobBoardPolicy
from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.shared.page_links import links_out
from app.pipelines.founder_customers.shared.page_reads import PageReads
from app.pipelines.founder_customers.shared.web_search import SearchCache
from app.pipelines.founder_customers.steps.research.page_text import (
    PageText,
    from_html,
    from_markdown,
    second_page,
)

logger = logging.getLogger(__name__)

# Three requests at most per site: robots.txt, the page, the second page,
# and room for redirects.
READ_POLICY: JobBoardPolicy = replace(
    DEFAULT_JOB_BOARD_POLICY,
    max_total_requests=400,
    overall_timeout_seconds=90.0,
    connect_timeout_seconds=5.0,
    read_timeout_seconds=8.0,
    max_response_bytes=2 * 1024 * 1024,
    max_decompressed_bytes=4 * 1024 * 1024,
)
CONCURRENT_SITES = 12
CACHE_TTL_SECONDS = 24 * 3600
_HTML = ("text/html", "application/xhtml+xml")


class Sites(Protocol):
    async def read_all(
        self, urls: Mapping[int, str], *, seconds: float
    ) -> dict[int, list[PageText]]: ...

    def usage(self) -> dict[str, int]: ...


class SiteReader:
    def __init__(
        self,
        fetcher: SafeFetcher,
        rendered: PageReads | None = None,
        cache: SearchCache | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._rendered = rendered
        self._cache = cache
        self._budget = JobBoardBudget(READ_POLICY)
        self.read = 0
        self.unread = 0
        self.cache_hits = 0

    async def aclose(self) -> None:
        await self._fetcher.aclose()

    def usage(self) -> dict[str, int]:
        return {
            "sites_read": self.read,
            "sites_unread": self.unread,
            "site_cache_hits": self.cache_hits,
        }

    async def read_all(
        self, urls: Mapping[int, str], *, seconds: float
    ) -> dict[int, list[PageText]]:
        """The pages read for each number, within `seconds` for all of them:
        a slow site costs only itself."""
        self._budget = JobBoardBudget(READ_POLICY)
        gate = asyncio.Semaphore(CONCURRENT_SITES)

        async def one(url: str) -> list[PageText]:
            async with gate:
                return await self._site(url)

        tasks = {number: asyncio.create_task(one(url)) for number, url in urls.items()}
        if not tasks:
            return {}
        try:
            await asyncio.wait(tasks.values(), timeout=seconds)
        finally:
            for task in tasks.values():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        found: dict[int, list[PageText]] = {}
        for number, task in tasks.items():
            pages = [] if task.cancelled() or task.exception() else task.result()
            if pages:
                found[number] = pages
        self.read += len(found)
        self.unread += len(tasks) - len(found)
        return found

    async def read_links(self, urls: Iterable[str], *, seconds: float) -> dict[str, list[str]]:
        """The links each page has to other websites, within `seconds` for
        all of them. Never through Olostep."""
        self._budget = JobBoardBudget(READ_POLICY)
        gate = asyncio.Semaphore(CONCURRENT_SITES)
        found: dict[str, list[str]] = {}

        async def one(url: str) -> None:
            host = (urlsplit(url).hostname or "").removeprefix("www.")
            if not host:
                return
            hosts = frozenset({host, f"www.{host}"})
            async with gate:
                robots = await self._robots(urlsplit(url).hostname or host, hosts)
                html = await self._html(url.replace("http://", "https://", 1), hosts, robots)
            if html:
                found[url] = await asyncio.to_thread(
                    lambda: links_out(BeautifulSoup(html, "html.parser"), url)
                )

        tasks = [asyncio.create_task(one(url)) for url in urls]
        if tasks:
            try:
                await asyncio.wait(tasks, timeout=seconds)
            finally:
                for task in tasks:
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return found

    async def _site(self, url: str) -> list[PageText]:
        key = "sourcing:customer-search:site:v3:" + hashlib.sha256(url.encode()).hexdigest()
        cached = await self._cached(key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        pages = await self._read(url)
        if pages:
            await self._store(key, pages)
        return pages

    async def _read(self, url: str) -> list[PageText]:
        parts = urlsplit(url)
        host = (parts.hostname or "").removeprefix("www.")
        if not host:
            return []
        hosts = frozenset({host, f"www.{host}"})
        robots = await self._robots(parts.hostname or host, hosts)
        first_url = url.replace("http://", "https://", 1)
        first = await self._html(first_url, hosts, robots)
        if first is None:
            return []
        page = await asyncio.to_thread(from_html, first, url)
        if page.is_thin:
            rendered = await self._render(url)
            if rendered is not None:
                return [
                    replace(
                        rendered,
                        title=page.title,
                        description=page.description,
                        contact_url=page.contact_url,
                        join_url=page.join_url,
                    )
                ]
            return [page] if page.title or page.text else []
        pages = [page]
        # A group's page on a shared site links to the host's about page, not
        # the group's, so only a site's own home page leads to a second one.
        if not parts.path.strip("/"):
            about = await asyncio.to_thread(second_page, first, first_url)
            if about is not None:
                second = await self._html(about.replace("http://", "https://", 1), hosts, robots)
                if second:
                    pages.append(await asyncio.to_thread(from_html, second, about))
        return pages

    async def _render(self, url: str) -> PageText | None:
        if self._rendered is None:
            return None
        markdown = await self._rendered.read(url)
        if not markdown:
            return None
        page = from_markdown(markdown, url)
        return None if page.is_thin else page

    async def _robots(self, host: str, hosts: frozenset[str]) -> RobotsPolicy:
        try:
            response = await self._fetcher.fetch(
                f"https://{host}/robots.txt", budget=self._budget, allowed_hosts=hosts
            )
        except Exception:  # noqa: BLE001 - unreachable robots.txt never blocks (RFC 9309)
            return RobotsPolicy.allow_all()
        if not response.is_success:
            return RobotsPolicy.allow_all()
        return RobotsPolicy.parse(response.body.decode("utf-8", errors="replace"))

    async def _html(self, url: str, hosts: frozenset[str], robots: RobotsPolicy) -> str | None:
        if not robots.is_allowed(urlsplit(url).path or "/"):
            return None
        try:
            response = await self._fetcher.fetch(
                url,
                budget=self._budget,
                accept_content_types=_HTML,
                allowed_hosts=hosts,
                allow_redirect=lambda to: robots.is_allowed(urlsplit(to).path or "/"),
            )
        except Exception:  # noqa: BLE001 - an unreadable page is no evidence
            return None
        if not response.is_success:
            return None
        return response.body.decode("utf-8", errors="replace")

    async def _cached(self, key: str) -> list[PageText] | None:
        if self._cache is None:
            return None
        try:
            raw = await self._cache.get(key)
            return [PageText(**page) for page in json.loads(raw)] if raw else None
        except Exception:  # noqa: BLE001 - an unreadable entry is a miss
            return None

    async def _store(self, key: str, pages: list[PageText]) -> None:
        if self._cache is None:
            return
        try:
            await self._cache.set(
                key, json.dumps([asdict(page) for page in pages]), CACHE_TTL_SECONDS
            )
        except Exception:  # noqa: BLE001 - a cache write failure only costs reuse
            logger.warning("customer_search.site_cache_write_failed")
