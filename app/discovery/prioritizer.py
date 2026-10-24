"""Single source of truth for page-type priority. Classification decides
*what* a page is; this decides how much it matters - kept separate so
neither concern leaks magic numbers into the other."""

from __future__ import annotations

from app.domain.website_discovery import DiscoverySource, PageType

# The order research wants under a small page budget: the homepage, then
# the company's own account of itself (about/company), its product overview,
# careers, official team/leadership pages, engineering, and only then
# editorial content. A priority, not a quota - most sites lack some of these.
PRIORITY_BY_PAGE_TYPE: dict[PageType, int] = {
    PageType.HOME: 100,
    PageType.ABOUT: 96,
    PageType.COMPANY: 95,
    PageType.PRODUCTS: 92,
    PageType.PRODUCT: 90,
    PageType.CAREERS: 88,
    PageType.JOBS: 87,
    PageType.LEADERSHIP: 84,
    PageType.TEAM: 83,
    PageType.PEOPLE: 82,
    PageType.ENGINEERING: 80,
    # A single posting: ATS ingestion reads boards, not posting pages.
    PageType.JOB: 78,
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
