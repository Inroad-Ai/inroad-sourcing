from __future__ import annotations

from app.discovery.prioritizer import priority_for, sort_key
from app.discovery.selector import select
from app.domain.website_discovery import DiscoveredPage, DiscoverySource, PageType, SiteScope


def _page(
    url: str,
    page_type: PageType,
    *,
    discovered_via: DiscoverySource = DiscoverySource.SITEMAP,
) -> DiscoveredPage:
    return DiscoveredPage(
        url=url,
        normalized_url=url,
        page_type=page_type,
        priority=priority_for(page_type),
        discovered_via=discovered_via,
        scope=SiteScope.ROOT_SITE,
    )


def test_careers_outranks_blog():
    assert priority_for(PageType.CAREERS) > priority_for(PageType.BLOG)


def test_about_outranks_contact():
    assert priority_for(PageType.ABOUT) > priority_for(PageType.CONTACT)


def test_other_is_lowest():
    assert priority_for(PageType.OTHER) < priority_for(PageType.DOCS)


def test_sort_key_orders_by_priority_descending():
    high = sort_key(priority=100, discovered_via=DiscoverySource.HOMEPAGE, url="a")
    low = sort_key(priority=10, discovered_via=DiscoverySource.HOMEPAGE, url="a")
    assert high < low


def test_sort_key_tie_breaks_by_source_then_url_deterministically():
    a = sort_key(priority=100, discovered_via=DiscoverySource.HOMEPAGE, url="a")
    b = sort_key(priority=100, discovered_via=DiscoverySource.SITEMAP, url="a")
    assert a < b  # homepage-discovered wins the tie over sitemap-discovered

    c = sort_key(priority=100, discovered_via=DiscoverySource.HOMEPAGE, url="a")
    d = sort_key(priority=100, discovered_via=DiscoverySource.HOMEPAGE, url="b")
    assert c < d  # same source: alphabetical URL order


def test_select_respects_max_selected():
    pages = [_page(f"https://x.com/blog/{i}", PageType.BLOG) for i in range(20)]
    selected = select(pages, max_selected=5)
    assert len(selected) == 5


def test_select_is_deterministic_across_runs():
    pages = [_page(f"https://x.com/blog/{i}", PageType.BLOG) for i in range(10)]
    first = select(pages, max_selected=5)
    second = select(pages, max_selected=5)
    assert [p.url for p in first] == [p.url for p in second]


def test_blog_flood_does_not_crowd_out_careers():
    blog_posts = [_page(f"https://x.com/blog/{i}", PageType.BLOG) for i in range(50)]
    careers = _page("https://x.com/careers", PageType.CAREERS)
    about = _page("https://x.com/about", PageType.ABOUT)

    selected = select([*blog_posts, careers, about], max_selected=10)

    selected_types = {p.page_type for p in selected}
    assert PageType.CAREERS in selected_types
    assert PageType.ABOUT in selected_types


def test_category_diversity_caps_per_type_representation():
    blog_posts = [_page(f"https://x.com/blog/{i}", PageType.BLOG) for i in range(50)]
    careers = _page("https://x.com/careers", PageType.CAREERS)

    selected = select([*blog_posts, careers], max_selected=10)

    blog_count = sum(1 for p in selected if p.page_type == PageType.BLOG)
    assert blog_count < 10  # diversity cap kept some slots for other categories
    assert careers in selected


def test_select_fills_remaining_slots_from_overflow_when_no_diversity_needed():
    blog_posts = [_page(f"https://x.com/blog/{i}", PageType.BLOG) for i in range(20)]
    # Only one category present - diversity cap still applies per-category,
    # but overflow should backfill remaining slots up to max_selected.
    selected = select(blog_posts, max_selected=8)
    assert len(selected) == 8
