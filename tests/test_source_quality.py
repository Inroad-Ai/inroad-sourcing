"""Source quality: editorial pages are never taken for official company
pages - in classification, crawl seed planning, second-hop scanning, and
extraction planning. The Stripe fixture mirrors the ten documents of the
2026-10-23 stub run (run 726f8144), whose old classification sent 17 of 20
extraction tasks to blog and guide articles. Pure, no network."""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import pytest

from app.crawl.crawl_planner import plan
from app.discovery.classifier import classify, editorial_type
from app.discovery.prioritizer import priority_for
from app.domain.extraction import DEFAULT_EXTRACTION_POLICY, ExtractorType
from app.domain.website_crawl import (
    DEFAULT_CRAWL_POLICY,
    CleanDocument,
    CrawlPolicy,
    FetchedDocument,
)
from app.domain.website_discovery import (
    DiscoveredPage,
    DiscoverySource,
    DiscoveryStats,
    PageType,
    SiteScope,
    WebsiteDiscoveryResult,
)
from app.extraction.planner import plan_tasks, select_documents
from scripts.run_one_research_job import TEST_LIMITS

# --- classification -----------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/blog/bring-your-own-team",
        "/blog/top-solo-founder-traits",
        "/guides/atlas/starting-a-remote-company",
        "/guides/best-practices-for-launching-and-scaling-platform-payments",
        "/guides/atlas/building-the-executive-team",
        "/guides/how-to-build-a-payments-team",
        "/guides/a-founders-guide-to-delegating-finance-work-to-agents",
        "/resources/more/founder-vesting",
        "/resources/more/how-to-start-a-painting-company",
        "/blog/developer-dashboard",
        "/en-us/blog/our-leadership-team",
        "/guides/pricing-ai-products-lessons-from-leading-ai-companies",
    ],
)
def test_editorial_articles_are_editorial_whatever_their_slug(path):
    assert classify(f"https://stripe.com{path}") is PageType.BLOG


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/news/2026/series-b", PageType.NEWS),
        ("/press/acme-acquires-widgets", PageType.PRESS),
        ("/newsroom/leadership-changes", PageType.PRESS),
        ("/blog", PageType.BLOG),
        ("/guides", PageType.BLOG),
    ],
)
def test_genuine_editorial_content_keeps_its_editorial_type(path, expected):
    """Kept as editorial (for signals and corroboration), not dropped."""
    assert classify(f"https://acme.com{path}") is expected


def test_an_editorial_sections_engineering_channel_is_engineering():
    assert classify("https://stripe.com/blog/engineering") is PageType.ENGINEERING
    assert classify("https://stripe.com/blog/engineering/page/2") is PageType.ENGINEERING
    assert classify("https://stripe.com/blog/engineering-hiring-tips") is PageType.BLOG


@pytest.mark.parametrize(
    "path",
    [
        "/guides/a-guide-to-the-marketplace-economy-what-sellers-need-to-know-about-tax",
        "/x/frequently-asked-questions-about-stripe-connect",
        "/solutions/how-to-start-a-company-fast",
    ],
)
def test_keywords_inside_a_long_slug_do_not_count(path):
    assert classify(f"https://stripe.com{path}") not in {
        PageType.ABOUT,
        PageType.COMPANY,
        PageType.TEAM,
        PageType.LEADERSHIP,
    }


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/", PageType.HOME),
        ("/about", PageType.ABOUT),
        ("/about-us", PageType.COMPANY),
        ("/company", PageType.COMPANY),
        ("/products", PageType.PRODUCTS),
        ("/payments/features", PageType.PRODUCT),
        ("/careers", PageType.CAREERS),
        ("/jobs", PageType.JOBS),
        ("/about/leadership", PageType.LEADERSHIP),
        ("/meet-the-team", PageType.TEAM),
        ("/our-people", PageType.TEAM),
        ("/engineering", PageType.ENGINEERING),
        ("/en-gb/about", PageType.ABOUT),
    ],
)
def test_official_company_pages_still_classify(path, expected):
    assert classify(f"https://acme.com{path}") is expected


@pytest.mark.parametrize(
    "path",
    [
        "/docs/default-team-pages",  # linear.app: a feature guide, not the team page
        "/docs/about-teams",
        "/help/articles/leadership-dashboards",
        "/support/careers-portal-setup",
        "/en-us/docs/products/billing",
        "/changelog/2026-10-new-team-features",
    ],
)
def test_product_docs_and_help_pages_are_docs_whatever_their_slug(path):
    assert classify(f"https://linear.app{path}") is PageType.DOCS


def test_a_docs_page_named_like_a_team_page_feeds_no_extractor():
    docs = [
        _doc("/", PageType.HOME, 3000),
        _doc(
            "/docs/default-team-pages", classify("https://stripe.com/docs/default-team-pages"), 5000
        ),
    ]
    ids = {doc.normalized_url: uuid.uuid4() for doc in docs}

    tasks, _ = plan_tasks(docs, document_ids=ids, policy=TEST_LIMITS.extraction)

    assert {task.extractor_type for task in tasks} == {ExtractorType.COMPANY_PROFILE}


def test_editorial_type_is_only_set_for_editorial_sections():
    assert editorial_type("https://acme.com/blog/x") is PageType.BLOG
    assert editorial_type("https://acme.com/fr/news/x") is PageType.NEWS
    assert editorial_type("https://acme.com/about/blog-policy") is None
    assert editorial_type("https://acme.com/") is None


# --- priorities and crawl seeds -----------------------------------------


def test_research_priority_order():
    order = [
        PageType.HOME,
        PageType.ABOUT,
        PageType.COMPANY,
        PageType.PRODUCTS,
        PageType.PRODUCT,
        PageType.CAREERS,
        PageType.LEADERSHIP,
        PageType.TEAM,
        PageType.ENGINEERING,
        PageType.BLOG,
    ]
    priorities = [priority_for(page_type) for page_type in order]
    assert priorities == sorted(priorities, reverse=True)
    assert len(set(priorities)) == len(priorities)


def _page(path: str, page_type: PageType | None = None, via=DiscoverySource.SITEMAP):
    url = f"https://stripe.com{path}"
    page_type = page_type or classify(url)
    return DiscoveredPage(
        url=url,
        normalized_url=url,
        page_type=page_type,
        priority=priority_for(page_type),
        discovered_via=via,
        scope=SiteScope.ROOT_SITE,
    )


def _discovery(pages: list[DiscoveredPage]) -> WebsiteDiscoveryResult:
    return WebsiteDiscoveryResult(
        domain="stripe.com",
        root_url="https://stripe.com",
        pages=pages,
        discovered_at=datetime.now(UTC),
        stats=DiscoveryStats(),
        warnings=[],
    )


STRIPE_DISCOVERED = [
    "/",
    "/about",
    "/products",
    "/billing/features",
    "/payments/features",
    "/careers",
    "/careers/compatibility",
    "/careers/emerging-talent",
    "/customers",
    "/blog/engineering",
    "/blog/bring-your-own-team",
    "/blog/top-solo-founder-traits",
    "/guides/atlas/starting-a-remote-company",
    "/guides/best-practices-for-launching-and-scaling-platform-payments",
    "/guides/how-to-build-a-payments-team",
    "/resources/more/founder-vesting",
]


def test_stripe_seeds_take_official_pages_before_any_article():
    seeds = plan(_discovery([_page(path) for path in STRIPE_DISCOVERED]), policy=TEST_LIMITS.crawl)
    paths = [urlsplit(seed.url).path or "/" for seed in seeds]

    assert len(seeds) == TEST_LIMITS.crawl.max_pages
    assert paths[:3] == ["/", "/about", "/products"]
    assert "/careers" in paths
    assert not any(editorial_type(seed.url) for seed in seeds if seed.page_type is PageType.BLOG)
    assert all(seed.page_type is not PageType.BLOG for seed in seeds)


def test_editorial_seeds_fill_only_what_official_pages_leave():
    pages = [_page("/"), _page("/about")] + [_page(f"/blog/post-{i}") for i in range(10)]
    seeds = plan(_discovery(pages), policy=CrawlPolicy(max_pages=5))

    assert [seed.page_type for seed in seeds] == [
        PageType.HOME,
        PageType.ABOUT,
        PageType.BLOG,
        PageType.BLOG,
        PageType.BLOG,
    ]


# --- second hop ---------------------------------------------------------


def _fetched(path: str, links: list[str], page_type: PageType) -> FetchedDocument:
    url = f"https://acme.com{path}"
    body = "".join(f'<a href="{link}">{link}</a>' for link in links)
    return FetchedDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        status_code=200,
        content_type="text/html",
        raw_body=f"<html><body>{body}</body></html>".encode(),
        raw_size_bytes=len(body),
        etag=None,
        last_modified=None,
        fetched_at=datetime.now(UTC),
        depth=0,
        page_type=page_type,
        parent_url=None,
    )


def test_an_article_index_cannot_use_up_the_second_hop_before_the_homepage():
    from app.crawl.controlled_crawler import ControlledCrawler
    from app.domain.website_crawl import CrawlStats

    policy = CrawlPolicy(second_hop_max_candidates=20, second_hop_max_selected=5)
    crawler = ControlledCrawler(
        policy=policy,
        root_url="https://acme.com",
        root_hostname="acme.com",
        fetcher=None,  # type: ignore[arg-type]  # never fetches here
        budget=None,  # type: ignore[arg-type]
    )
    blog = _fetched("/blog", [f"/blog/post-{i}" for i in range(50)], PageType.BLOG)
    home = _fetched("/", ["/about", "/team", "/careers"], PageType.HOME)

    # The blog index finished first.
    targets = crawler._extract_second_hop_targets(
        [blog, home], seen_normalized=set(), depth=1, stats=CrawlStats(planned_pages=2)
    )

    paths = [urlsplit(target.url).path for target in targets]
    assert paths[:3] == ["/about", "/careers", "/team"]


# --- extraction planning ------------------------------------------------


def _text(chars: int) -> str:
    paragraph = ("Plain first-party text about the company and what it does. " * 8).strip()
    paragraphs = [paragraph] * (chars // (len(paragraph) + 2) + 1)
    return "\n\n".join(paragraphs)[:chars]


def _doc(path: str, page_type: PageType, chars: int) -> CleanDocument:
    url = f"https://stripe.com{path}"
    text = _text(chars)
    return CleanDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        canonical_url=None,
        page_type=page_type,
        depth=0,
        http_status=200,
        content_type="text/html",
        fetched_at=datetime.now(UTC),
        raw_size_bytes=chars,
        etag=None,
        last_modified=None,
        raw_content_hash="h",
        clean_content_hash="c",
        clean_text=text,
        clean_text_length=len(text),
        original_clean_text_length=len(text),
        truncated=False,
        title=None,
        description=None,
        language=None,
        parent_url=None,
    )


# The ten stored documents, with the page types they were stored under.
STRIPE_STORED = [
    ("/", PageType.HOME, 9955),
    ("/about", PageType.ABOUT, 2153),
    ("/blog/bring-your-own-team", PageType.TEAM, 12536),
    ("/blog/developer-dashboard", PageType.ENGINEERING, 10737),
    ("/blog/top-solo-founder-traits", PageType.LEADERSHIP, 16438),
    ("/careers", PageType.CAREERS, 4997),
    ("/customers", PageType.CUSTOMERS, 15991),
    ("/guides/atlas/starting-a-remote-company", PageType.COMPANY, 44602),
    (
        "/guides/best-practices-for-launching-and-scaling-platform-payments",
        PageType.PRODUCT,
        30849,
    ),
    ("/products", PageType.PRODUCTS, 10505),
]


def _plan(stored: list[tuple[str, PageType, int]], *, reclassify: bool):
    docs = [
        _doc(path, classify(f"https://stripe.com{path}") if reclassify else page_type, chars)
        for path, page_type, chars in stored
    ]
    ids = {doc.normalized_url: uuid.uuid4() for doc in docs}
    tasks, _ = plan_tasks(docs, document_ids=ids, policy=TEST_LIMITS.extraction)
    return tasks, ids


def _allocation(tasks, ids) -> Counter:
    path_of = {doc_id: urlsplit(url).path or "/" for url, doc_id in ids.items()}
    return Counter((task.extractor_type, path_of[task.chunk.source_document_id]) for task in tasks)


@pytest.mark.parametrize("reclassify", [False, True], ids=["stored-types", "new-classifier"])
def test_stripe_tasks_come_from_official_pages(reclassify):
    tasks, ids = _plan(STRIPE_STORED, reclassify=reclassify)
    allocation = _allocation(tasks, ids)
    sources = {path for _, path in allocation}

    assert allocation[(ExtractorType.COMPANY_PROFILE, "/")] >= 1
    assert allocation[(ExtractorType.COMPANY_PROFILE, "/about")] == 1
    assert allocation[(ExtractorType.PRODUCTS, "/products")] >= 1
    assert allocation[(ExtractorType.HIRING, "/careers")] >= 1
    # No article is a source for anything, and nothing fills leadership.
    assert not any(editorial_type(f"https://stripe.com{path}") for path in sources)
    assert not any(task.extractor_type is ExtractorType.LEADERSHIP for task in tasks)
    assert not any(task.extractor_type is ExtractorType.ENGINEERING for task in tasks)
    # Caps.
    per_extractor = Counter(task.extractor_type for task in tasks)
    assert max(per_extractor.values()) <= TEST_LIMITS.extraction.per_extractor_task_limit
    assert len(tasks) <= TEST_LIMITS.extraction.max_total_tasks
    # Lineage: every task points at its own document.
    for task in tasks:
        assert ids[task.chunk.source_url] == task.chunk.source_document_id


def test_a_long_company_page_does_not_starve_the_homepage():
    docs = [
        _doc("/company", PageType.COMPANY, 40000),  # six chunks on its own
        _doc("/", PageType.HOME, 9000),
    ]
    ids = {doc.normalized_url: uuid.uuid4() for doc in docs}

    tasks, _ = plan_tasks(docs, document_ids=ids, policy=TEST_LIMITS.extraction)

    allocation = _allocation(tasks, ids)
    assert allocation[(ExtractorType.COMPANY_PROFILE, "/")] >= 2
    first = tasks[0]
    assert urlsplit(first.chunk.source_url).path in ("", "/")  # homepage first


def test_the_overview_comes_before_a_feature_page():
    docs = [
        _doc("/billing/features", PageType.PRODUCT, 3000),
        _doc("/payments/features", PageType.PRODUCT, 3000),
        _doc("/products", PageType.PRODUCTS, 3000),
    ]
    ids = {doc.normalized_url: uuid.uuid4() for doc in docs}

    tasks, _ = plan_tasks(docs, document_ids=ids, policy=TEST_LIMITS.extraction)

    assert urlsplit(tasks[0].chunk.source_url).path == "/products"


def test_extractors_share_the_total_task_cap():
    docs = [
        _doc("/about", PageType.ABOUT, 20000),
        _doc("/products", PageType.PRODUCTS, 20000),
        _doc("/careers", PageType.CAREERS, 20000),
        _doc("/leadership", PageType.LEADERSHIP, 20000),
        _doc("/engineering", PageType.ENGINEERING, 20000),
    ]
    ids = {doc.normalized_url: uuid.uuid4() for doc in docs}
    policy = TEST_LIMITS.extraction  # 5 per extractor, 20 in total

    tasks, _ = plan_tasks(docs, document_ids=ids, policy=policy)

    per_extractor = Counter(task.extractor_type for task in tasks)
    assert len(tasks) == policy.max_total_tasks
    assert set(per_extractor) == set(ExtractorType)  # leadership isn't cut off last
    assert max(per_extractor.values()) - min(per_extractor.values()) <= 1


def test_an_engineering_channel_post_is_an_engineering_source():
    docs = [_doc("/blog/engineering/how-we-test-payments-at-scale", PageType.ENGINEERING, 3000)]
    ids = {doc.normalized_url: uuid.uuid4() for doc in docs}

    tasks, _ = plan_tasks(docs, document_ids=ids, policy=DEFAULT_EXTRACTION_POLICY)

    assert {task.extractor_type for task in tasks} == {ExtractorType.ENGINEERING}


def test_selection_alternates_between_extractors_under_max_documents():
    docs = [_doc(f"/careers/role-{i}", PageType.CAREERS, 3000) for i in range(10)] + [
        _doc("/about", PageType.ABOUT, 3000),
        _doc("/products", PageType.PRODUCTS, 3000),
    ]
    policy = replace(TEST_LIMITS.extraction, max_documents=3)

    selected = select_documents(docs, policy=policy)

    assert {urlsplit(doc.url).path for doc in selected} == {
        "/about",
        "/products",
        "/careers/role-0",
    }


def test_no_official_pages_means_no_tasks_rather_than_filler():
    docs = [
        _doc("/blog/top-solo-founder-traits", PageType.LEADERSHIP, 16000),
        _doc("/guides/atlas/starting-a-remote-company", PageType.COMPANY, 16000),
    ]
    ids = {doc.normalized_url: uuid.uuid4() for doc in docs}

    tasks, chunks = plan_tasks(docs, document_ids=ids, policy=DEFAULT_EXTRACTION_POLICY)

    assert (tasks, chunks) == ([], 0)


def test_default_crawl_policy_is_unchanged():
    assert DEFAULT_CRAWL_POLICY.max_pages == 30
    assert DEFAULT_CRAWL_POLICY.respect_robots is True
