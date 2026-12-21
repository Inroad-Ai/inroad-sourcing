"""Step 4.1: the customers each competitor shows off. For each of the first
few competitors: read its home page for the link to its customers page, read
that page, take the names on it.

Our own fetcher reads first (robots.txt before anything). Olostep reads a page
only to fill a gap: our fetcher got the page but it has no customers link, or
too few names, because it needs a browser. Olostep never reads a page the site
refused or one that is dead. A competitor with no customers page at all gets
one web search, and only a result on its own site that looks like a customers
page is used."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from app.pipelines.founder_customers.core.searches import COMPETITOR_CUSTOMERS
from app.pipelines.founder_customers.schemas.customer_search import FoundCompetitor
from app.pipelines.founder_customers.shared.own_pages import OwnPages
from app.pipelines.founder_customers.shared.page_reads import PageReads
from app.pipelines.founder_customers.shared.text import domain_of
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies.customer_pages import (
    CUSTOMERS_PATH,
    customer_names,
    customers_link,
)
from app.pipelines.founder_customers.steps.companies.rules import PageItem
from app.pipelines.founder_customers.steps.companies.sources.base import LeadContext


class CompetitorCustomers:
    def __init__(
        self,
        own: OwnPages | None,
        browser: PageReads | None,
        search: WebSearch | None,
    ) -> None:
        self._own = own
        self._browser = browser
        self._search = search
        self.read_by_us = 0
        self.read_by_browser = 0
        self.found_by_search = 0

    async def aclose(self) -> None:
        if self._own is not None:
            await self._own.aclose()

    def usage(self) -> dict[str, int]:
        return {
            "customer_pages_read": self.read_by_us,
            "customer_pages_browser_reads": self.read_by_browser,
            "customer_pages_found_by_search": self.found_by_search,
        }

    async def pages(self, context: LeadContext) -> list[PageItem]:
        if self._own is None or not context.plan.is_on(COMPETITOR_CUSTOMERS):
            return []
        competitors = [c for c in context.competitors if c.website]
        chosen = competitors[: context.policy.max_customer_page_competitors]
        found = await asyncio.gather(*(self._customer_page(c, context) for c in chosen))
        items: list[PageItem] = []
        for entry in found:
            if entry is not None:
                url, competitor, names = entry
                items.append(PageItem(len(items) + 1, competitor, url, tuple(names)))
        return items

    async def _customer_page(
        self, competitor: FoundCompetitor, context: LeadContext
    ) -> tuple[str, str, list[str]] | None:
        assert self._own is not None
        home = await self._own.read(competitor.website)
        link = None
        if home.outcome == "read":
            link = customers_link(home.html or "", competitor.website)
            if link is None:
                link = await self._link_in_browser(competitor.website)
        if link is None and home.outcome != "failed":
            link = await self._link_by_search(competitor)
        if link is None:
            return None
        names = await self._names(link, competitor, context)
        return (link, competitor.name, names) if names else None

    async def _link_in_browser(self, url: str) -> str | None:
        markdown = await self._browser_read(url)
        return customers_link(markdown, url) if markdown else None

    async def _names(
        self, link: str, competitor: FoundCompetitor, context: LeadContext
    ) -> list[str]:
        assert self._own is not None
        limit = context.policy.max_names_per_page
        page = await self._own.read(link)
        names: list[str] = []
        if page.outcome == "read":
            self.read_by_us += 1
            names = customer_names(page.html or "", link, competitor=competitor.name, limit=limit)
        if page.outcome == "read" and len(names) < context.policy.min_page_names:
            markdown = await self._browser_read(link)
            if markdown:
                rendered = customer_names(markdown, link, competitor=competitor.name, limit=limit)
                names = rendered if len(rendered) > len(names) else names
        return names

    async def _browser_read(self, url: str) -> str | None:
        if self._browser is None:
            return None
        markdown = await self._browser.read(url)
        if markdown:
            self.read_by_browser += 1
        return markdown

    async def _link_by_search(self, competitor: FoundCompetitor) -> str | None:
        if self._search is None:
            return None
        own = domain_of(competitor.website)
        hits = await self._search.search(f"{competitor.name} customers case studies")
        for hit in hits:
            if domain_of(hit.url) == own and CUSTOMERS_PATH.search(urlsplit(hit.url).path):
                self.found_by_search += 1
                return hit.url
        return None
