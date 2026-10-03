"""Single source of truth for page-type priority. Classification decides
*what* a page is; this decides how much it matters - kept separate so
neither concern leaks magic numbers into the other."""

from __future__ import annotations

from app.domain.website_discovery import DiscoverySource, PageType

PRIORITY_BY_PAGE_TYPE: dict[PageType, int] = {
    PageType.HOME: 100,
    PageType.CAREERS: 100,
    PageType.JOBS: 100,
    PageType.JOB: 100,
    PageType.TEAM: 95,
    PageType.LEADERSHIP: 95,
    PageType.PEOPLE: 92,
    PageType.ABOUT: 90,
    PageType.COMPANY: 90,
    PageType.ENGINEERING: 85,
    PageType.PRODUCT: 80,
    PageType.PRODUCTS: 80,
    PageType.CUSTOMERS: 70,
    PageType.NEWS: 65,
    PageType.PRESS: 65,
    PageType.BLOG: 50,
    PageType.CONTACT: 30,
    PageType.SECURITY: 25,
    PageType.DOCS: 20,
    PageType.OTHER: 10,
}

# Tie-break order when two pages share a priority: a page found via a more
# direct source outranks one found deep in a sitemap.
_SOURCE_RANK: dict[DiscoverySource, int] = {
    DiscoverySource.ROOT: 0,
    DiscoverySource.HOMEPAGE: 1,
    DiscoverySource.ROBOTS: 2,
    DiscoverySource.SITEMAP: 3,
    DiscoverySource.SITEMAP_INDEX: 4,
}


def priority_for(page_type: PageType) -> int:
    return PRIORITY_BY_PAGE_TYPE[page_type]


def sort_key(*, priority: int, discovered_via: DiscoverySource, url: str) -> tuple[int, int, str]:
    """Descending priority, ascending source rank, ascending URL - a total
    order so selection is deterministic across runs."""
    return (-priority, _SOURCE_RANK[discovered_via], url)
