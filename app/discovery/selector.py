"""Diversity-aware final selection. Without this, a sitemap with a
thousand blog posts would crowd out the one careers page the whole
discovery was for. Deterministic: same input always produces the same
selection."""

from __future__ import annotations

from app.discovery.prioritizer import sort_key
from app.domain.website_discovery import DiscoveredPage, PageType

# Once this many pages of one PageType have been selected, further pages
# of that type are skipped in favor of other categories - until the
# remaining budget has nothing left but that category.
_PER_CATEGORY_CAP = 5


def select(pages: list[DiscoveredPage], *, max_selected: int) -> list[DiscoveredPage]:
    ordered = sorted(
        pages,
        key=lambda p: sort_key(priority=p.priority, discovered_via=p.discovered_via, url=p.url),
    )

    selected: list[DiscoveredPage] = []
    per_category: dict[PageType, int] = {}
    overflow: list[DiscoveredPage] = []

    for page in ordered:
        if len(selected) >= max_selected:
            break
        count = per_category.get(page.page_type, 0)
        if count >= _PER_CATEGORY_CAP:
            overflow.append(page)
            continue
        selected.append(page)
        per_category[page.page_type] = count + 1

    for page in overflow:
        if len(selected) >= max_selected:
            break
        selected.append(page)

    return selected
