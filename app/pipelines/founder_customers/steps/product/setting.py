"""The product setting for the job seeker's company research: the same
discovery, crawl, Olostep gap filling and extractors, with a smaller budget
and only the pages that describe a product. The job seeker's own defaults
are not touched; these are separate values passed to the same services."""

from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import urlsplit

from app.discovery.prioritizer import priority_for
from app.domain.extraction import DEFAULT_EXTRACTION_POLICY, ExtractorType
from app.domain.website_crawl import DEFAULT_CRAWL_POLICY
from app.domain.website_discovery import DEFAULT_POLICY, PageType, WebsiteDiscoveryResult

DISCOVERY = replace(DEFAULT_POLICY, max_selected_pages=30, overall_timeout_seconds=20.0)
CRAWL = replace(
    DEFAULT_CRAWL_POLICY,
    max_pages=10,
    max_depth=1,
    max_total_requests=20,
    per_category_page_cap=3,
    second_hop_max_selected=3,
    overall_timeout_seconds=40.0,
)
EXTRACTION = replace(
    DEFAULT_EXTRACTION_POLICY,
    max_documents=10,
    max_total_chunks=16,
    per_extractor_task_limit=5,
    max_total_tasks=8,
    overall_extraction_deadline_seconds=90.0,
)
# Hiring, leadership and engineering say nothing about what is sold.
SKIP_EXTRACTORS = frozenset(
    {ExtractorType.HIRING, ExtractorType.LEADERSHIP, ExtractorType.ENGINEERING}
)
OLOSTEP_CALLS = 3
# 8 extraction calls, the summary, and one retry of it.
LLM_CALLS = 10
# Kept out of the extractors' reach: their retries must not leave the summary,
# which names the buyer types, with no call.
SUMMARY_CALLS = 2
DEADLINE_SECONDS = 180.0

_PRODUCT_TYPES = frozenset(
    {
        PageType.HOME,
        PageType.ABOUT,
        PageType.COMPANY,
        PageType.PRODUCT,
        PageType.PRODUCTS,
        PageType.CUSTOMERS,
    }
)
# Pages the classifier calls "other" that say most about a product. The
# classifier is shared, so they are picked here instead of given a new type.
_PRODUCT_PATHS = re.compile(
    r"/(pricing|plans|price|features|solutions|use-?cases|integrations|platform|"
    r"case-stud|stories|customers|why-)",
    re.I,
)


# A translated copy (/fr/about) repeats a page already read.
_LOCALE = re.compile(r"^/[a-z]{2}(-[a-z]{2})?(/|$)", re.I)


def describes_product(url: str, page_type: PageType) -> bool:
    path = urlsplit(url).path
    if _LOCALE.match(path):
        return False
    return page_type in _PRODUCT_TYPES or bool(_PRODUCT_PATHS.search(path))


def product_pages(discovery: WebsiteDiscoveryResult) -> WebsiteDiscoveryResult:
    """Only the pages that describe the product, so the crawl budget goes to
    them and not to careers, team or blog pages."""
    kept = []
    for page in discovery.pages:
        if not describes_product(page.url, page.page_type):
            continue
        if page.page_type not in _PRODUCT_TYPES:
            page = replace(
                page, page_type=PageType.PRODUCT, priority=priority_for(PageType.PRODUCT)
            )
        kept.append(page)
    return replace(discovery, pages=kept)


# The summary call sees every page at once: about 12,000 tokens.
SUMMARY_MAX_INPUT = 45_000  # bytes
SUMMARY_MAX_OUTPUT = 4_096
