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

Editorial categories (blog, news, press) only get the pages the official
categories leave over: breadth across official pages first, so an article
never takes a slot a second product or careers page could have had."""

from __future__ import annotations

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
    # Group by category, preserving each group's internal priority order
    # (already sorted). Categories are then visited in the order their
    # best (first) remaining page would sort - i.e. the category whose top
    # page has the best sort_key goes first in each round-robin pass.
    groups: dict[PageType, list[DiscoveredPage]] = {}
    for page in ordered:
        groups.setdefault(page.page_type, []).append(page)

    by_best_page = sorted(
        groups.keys(),
        key=lambda pt: sort_key(
            priority=groups[pt][0].priority,
            discovered_via=groups[pt][0].discovered_via,
            url=groups[pt][0].url,
        ),
    )
    official = [pt for pt in by_best_page if pt not in _EDITORIAL_TYPES]
    editorial = [pt for pt in by_best_page if pt in _EDITORIAL_TYPES]

    selected: list[DiscoveredPage] = []
    taken_per_category: dict[PageType, int] = dict.fromkeys(groups, 0)
    cursor_per_category: dict[PageType, int] = dict.fromkeys(groups, 0)

    for category_order in (official, editorial):
        progressed = True
        while len(selected) < policy.max_pages and progressed:
            progressed = False
            for page_type in category_order:
                if len(selected) >= policy.max_pages:
                    break
                if taken_per_category[page_type] >= policy.per_category_page_cap:
                    continue
                cursor = cursor_per_category[page_type]
                group = groups[page_type]
                if cursor >= len(group):
                    continue
                selected.append(group[cursor])
                cursor_per_category[page_type] = cursor + 1
                taken_per_category[page_type] += 1
                progressed = True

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
