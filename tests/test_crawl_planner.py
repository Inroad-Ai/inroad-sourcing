"""app/crawl/crawl_planner.py: category-aware round-robin allocation,
deliberately different from app/discovery/selector.py's flat per-category
cap - see the module docstring for why."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.crawl.crawl_planner import is_announcement, plan
from app.discovery.prioritizer import priority_for
from app.domain.website_crawl import CrawlPolicy, CrawlProvenance
from app.domain.website_discovery import (
    DiscoveredPage,
    DiscoverySource,
    DiscoveryStats,
    PageType,
    SiteScope,
    WebsiteDiscoveryResult,
)


def _page(
    path: str,
    page_type: PageType,
    *,
    priority: int,
    scope: SiteScope = SiteScope.ROOT_SITE,
    discovered_via: DiscoverySource = DiscoverySource.HOMEPAGE,
) -> DiscoveredPage:
    url = f"https://acme.com{path}"
    return DiscoveredPage(
        url=url,
        normalized_url=url,
        page_type=page_type,
        priority=priority,
        discovered_via=discovered_via,
        scope=scope,
    )


def _discovery_result(pages: list[DiscoveredPage]) -> WebsiteDiscoveryResult:
    return WebsiteDiscoveryResult(
        domain="acme.com",
        root_url="https://acme.com",
        pages=pages,
        discovered_at=datetime.now(UTC),
        stats=DiscoveryStats(),
        warnings=[],
    )


def test_category_diversity_when_pool_is_imbalanced() -> None:
    pages = [_page(f"/blog/{i}", PageType.BLOG, priority=50) for i in range(20)]
    pages += [_page(f"/product/{i}", PageType.PRODUCT, priority=80) for i in range(8)]
    pages += [_page("/careers", PageType.CAREERS, priority=100)]
    pages.append(_page("/about", PageType.ABOUT, priority=90))
    pages.append(_page("/team", PageType.TEAM, priority=95))

    discovery = _discovery_result(pages)
    policy = CrawlPolicy(max_pages=10, per_category_page_cap=8)

    targets = plan(discovery, policy=policy)

    selected_types = {t.page_type for t in targets}
    assert PageType.CAREERS in selected_types
    assert PageType.ABOUT in selected_types
    assert PageType.TEAM in selected_types
    # Not dominated entirely by the largest pool (blog).
    blog_count = sum(1 for t in targets if t.page_type == PageType.BLOG)
    assert blog_count < len(targets)


def test_non_root_site_pages_never_appear_in_output() -> None:
    pages = [
        _page("/about", PageType.ABOUT, priority=90),
        _page(
            "/careers", PageType.CAREERS, priority=100, scope=SiteScope.SAME_ORGANIZATION_SUBDOMAIN
        ),
        _page("/external", PageType.OTHER, priority=10, scope=SiteScope.EXTERNAL),
    ]
    discovery = _discovery_result(pages)
    targets = plan(discovery, policy=CrawlPolicy())

    assert len(targets) == 1
    assert targets[0].scope == SiteScope.ROOT_SITE


def test_max_pages_smaller_than_pool_fills_proportionally() -> None:
    pages = [_page(f"/blog/{i}", PageType.BLOG, priority=50) for i in range(10)]
    pages.append(_page("/careers", PageType.CAREERS, priority=100))
    pages.append(_page("/about", PageType.ABOUT, priority=90))

    discovery = _discovery_result(pages)
    targets = plan(discovery, policy=CrawlPolicy(max_pages=3, per_category_page_cap=8))

    assert len(targets) == 3
    selected_types = {t.page_type for t in targets}
    assert PageType.CAREERS in selected_types
    assert PageType.ABOUT in selected_types


def test_empty_discovery_result_returns_empty_plan() -> None:
    discovery = _discovery_result([])
    assert plan(discovery, policy=CrawlPolicy()) == []


def test_all_seeds_get_depth_zero_and_discovery_seed_provenance() -> None:
    pages = [_page("/about", PageType.ABOUT, priority=90)]
    discovery = _discovery_result(pages)
    targets = plan(discovery, policy=CrawlPolicy())

    assert len(targets) == 1
    target = targets[0]
    assert target.depth == 0
    assert target.parent_url is None
    assert target.discovered_via == CrawlProvenance.DISCOVERY_SEED


def test_deterministic_ordering_across_repeated_calls() -> None:
    pages = [_page(f"/blog/{i}", PageType.BLOG, priority=50) for i in range(5)]
    pages.append(_page("/careers", PageType.CAREERS, priority=100))
    discovery = _discovery_result(pages)
    policy = CrawlPolicy(max_pages=4)

    first = [t.normalized_url for t in plan(discovery, policy=policy)]
    second = [t.normalized_url for t in plan(discovery, policy=policy)]
    assert first == second


def test_a_funding_announcement_is_read_before_second_core_pages_and_docs_come_last() -> None:
    """infisical.com, 2026-11-05: two /docs pages took slots from /blog/series-b."""
    pages = [
        _page(path, page_type, priority=priority_for(page_type))
        for path, page_type in [
            ("/", PageType.HOME),
            ("/about", PageType.ABOUT),
            ("/platform/a", PageType.PRODUCT),
            ("/platform/b", PageType.PRODUCT),
            ("/careers", PageType.CAREERS),
            ("/customers", PageType.CUSTOMERS),
            ("/docs", PageType.DOCS),
            ("/docs/api", PageType.DOCS),
            ("/blog/series-b", PageType.BLOG),
            ("/blog/vault-alternatives", PageType.BLOG),
        ]
    ]

    seeds = plan(_discovery_result(pages), policy=CrawlPolicy(max_pages=8))

    assert [seed.url.removeprefix("https://acme.com") for seed in seeds] == [
        "/",
        "/about",
        "/platform/a",
        "/careers",
        "/customers",
        "/blog/series-b",
        "/platform/b",
        "/blog/vault-alternatives",
    ]


@pytest.mark.parametrize(
    ("path", "announces"),
    [
        ("/blog/series-b", True),
        ("/news/acme-raises-20m", True),
        ("/press/acme-acquires-widgets", True),
        ("/blog/best-practices-for-launching-and-scaling", False),
        ("/blog/25-000-github-stars", False),
    ],
)
def test_an_announcement_is_known_by_its_slug(path: str, announces: bool) -> None:
    assert is_announcement(f"https://acme.com{path}") is announces
