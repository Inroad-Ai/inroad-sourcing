"""Turns a WebsiteDiscoveryResult + CrawlPolicy into an ordered,
quota-respecting list of CrawlTarget seeds for ControlledCrawler. Only
plans SiteScope.ROOT_SITE pages - SAME_ORGANIZATION_SUBDOMAIN/EXTERNAL
pages from discovery are recorded in discovery's own result already, but
are never planned for fetch here (see CLAUDE.md's scope policy - this PR
does not extend scope).

Uses a round-robin-by-category allocation, deliberately different from
app/discovery/selector.py's flat per-category cap: selector.py optimizes
"don't let a sitemap flood crowd out rare categories but still prefer top
priority overall," filling the single highest-priority category first and
only backfilling others if room remains. The planner instead optimizes for
guaranteed category breadth, since the crawl's downstream consumer (a
content pipeline feeding LLM extraction) benefits more from category
diversity than from several near-duplicate CAREERS pages crowding out an
ABOUT or TEAM page.

Order: one page of each core category (home, about, products, careers,
team, customers...), then up to _MAX_ANNOUNCEMENTS editorial posts whose
address announces company news (a funding round, an acquisition),
then the rest of the core categories, then other editorial pages, and only
then docs, contact, security and unclassified pages. A small page budget
(the local runner reads 10) once spent two slots on /docs while a "series-b"
post, the company's own funding news, was never read (infisical.com,
2026-11-05)."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.discovery.prioritizer import sort_key
from app.domain.website_crawl import CrawlPolicy, CrawlProvenance, CrawlTarget
from app.domain.website_discovery import DiscoveredPage, PageType, SiteScope, WebsiteDiscoveryResult

# prioritizer.sort_key's tie-break table is keyed on DiscoverySource (PR
# #3's own provenance), which CrawlTarget.discovered_via (CrawlProvenance)
# is not - a planned CrawlTarget is built from discovery's DiscoveredPage
# BEFORE it becomes a CrawlTarget, so sort_key is called here on the
# DiscoveredPage's own (priority, discovered_via, url), never on a
# CrawlTarget. See app/crawl/controlled_crawler.py for the analogous
# second-hop case, which sorts CrawlTargets directly and needs its own
# small sort key since those carry CrawlProvenance, not DiscoverySource.

_EDITORIAL_TYPES = frozenset({PageType.BLOG, PageType.NEWS, PageType.PRESS})
_LOW_VALUE_TYPES = frozenset({PageType.DOCS, PageType.CONTACT, PageType.SECURITY, PageType.OTHER})
_MAX_ANNOUNCEMENTS = 2
# Words in an article's slug that mark company news rather than content
# marketing: "/blog/series-b", "/news/acme-raises-20m", "/press/acquires-x".
# Not "launch" or "partner": guides use them ("best-practices-for-launching").
_ANNOUNCEMENT = re.compile(
    r"(?:^|[-_/])(series-[a-f]|seed-round|funding|raises|raised|acquires|acquired|"
    r"acquisition|announcing|ipo)(?:$|[-_/])",
    re.I,
)


def plan(discovery: WebsiteDiscoveryResult, *, policy: CrawlPolicy) -> list[CrawlTarget]:
    seeds = [p for p in discovery.pages if p.scope == SiteScope.ROOT_SITE]
    ordered = sorted(
        seeds,
        key=lambda p: sort_key(priority=p.priority, discovered_via=p.discovered_via, url=p.url),
    )
    return _round_robin_allocate(ordered, policy=policy)


def _round_robin_allocate(
    ordered: list[DiscoveredPage], *, policy: CrawlPolicy
) -> list[CrawlTarget]:
    announcements = [
        p for p in ordered if p.page_type in _EDITORIAL_TYPES and is_announcement(p.url)
    ][:_MAX_ANNOUNCEMENTS]
    chosen = {p.url for p in announcements}
    # Grouped by category, each group keeping its priority order; categories
    # are visited in the order their best page sorts.
    groups: dict[PageType, list[DiscoveredPage]] = {}
    for page in ordered:
        if page.url not in chosen:
            groups.setdefault(page.page_type, []).append(page)
    by_best_page = sorted(
        groups,
        key=lambda pt: sort_key(
            priority=groups[pt][0].priority,
            discovered_via=groups[pt][0].discovered_via,
            url=groups[pt][0].url,
        ),
    )
    core = [pt for pt in by_best_page if pt not in _EDITORIAL_TYPES | _LOW_VALUE_TYPES]
    editorial = [pt for pt in by_best_page if pt in _EDITORIAL_TYPES]
    low_value = [pt for pt in by_best_page if pt in _LOW_VALUE_TYPES]

    allocator = _Allocator(groups, policy)
    allocator.take(core, rounds=1)
    allocator.add(announcements)
    allocator.take(core)
    allocator.take(editorial)
    allocator.take(low_value)
    selected = allocator.selected

    return [
        CrawlTarget(
            url=page.url,
            normalized_url=page.normalized_url,
            page_type=page.page_type,
            priority=page.priority,
            discovered_via=CrawlProvenance.DISCOVERY_SEED,
            scope=page.scope,
            depth=0,
            parent_url=None,
        )
        for page in selected
    ]


def is_announcement(url: str) -> bool:
    return bool(_ANNOUNCEMENT.search(urlsplit(url).path))


class _Allocator:
    """Round-robin over categories within the page budget and the
    per-category cap; each call continues where the last one stopped."""

    def __init__(self, groups: dict[PageType, list[DiscoveredPage]], policy: CrawlPolicy) -> None:
        self._groups = groups
        self._policy = policy
        self._cursor: dict[PageType, int] = dict.fromkeys(groups, 0)
        self.selected: list[DiscoveredPage] = []

    def add(self, pages: list[DiscoveredPage]) -> None:
        self.selected.extend(pages[: self._room()])

    def take(self, categories: list[PageType], *, rounds: int | None = None) -> None:
        done = 0
        progressed = True
        while progressed and self._room() and (rounds is None or done < rounds):
            progressed = False
            for page_type in categories:
                if not self._room():
                    break
                cursor = self._cursor[page_type]
                if cursor >= min(len(self._groups[page_type]), self._policy.per_category_page_cap):
                    continue
                self.selected.append(self._groups[page_type][cursor])
                self._cursor[page_type] = cursor + 1
                progressed = True
            done += 1

    def _room(self) -> int:
        return max(0, self._policy.max_pages - len(self.selected))
