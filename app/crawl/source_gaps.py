"""Decides what, if anything, Olostep should be asked for after a crawl.
Pure: documents in, a bounded list of actions out. The first-party crawl is
always the default; an action exists only for a concrete gap it left:

- an official page it fetched but got too little text from (typically
  rendered by JavaScript): a rendered SCRAPE of that same URL;
- an authoritative category with no usable page at all (no about/company,
  products, careers or leadership page): a site-restricted SEARCH on the
  company's own domain, whose hits are then fetched first-party.

Editorial URLs (blog, guides, news, press) are never a gap and never a
search hit worth taking: they don't feed company-profile or leadership
extraction anyway (app/extraction/planner.py)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.discovery.classifier import classify, editorial_type
from app.discovery.url_normalizer import normalize
from app.domain.olostep import OlostepOperation, OlostepPolicy, SearchHit
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import PageType


@dataclass(frozen=True)
class SourceGap:
    name: str
    page_types: tuple[PageType, ...]
    query_terms: str


# Best first: what research most needs when a site hides it from the crawler.
SEARCH_GAPS: tuple[SourceGap, ...] = (
    SourceGap("about", (PageType.ABOUT, PageType.COMPANY), "about company"),
    SourceGap("products", (PageType.PRODUCTS, PageType.PRODUCT), "products"),
    SourceGap("careers", (PageType.CAREERS, PageType.JOBS), "careers jobs"),
    SourceGap(
        "leadership", (PageType.LEADERSHIP, PageType.TEAM, PageType.PEOPLE), "leadership team"
    ),
)

# Official page types worth a rendered re-fetch when the crawl read too little.
SCRAPE_PRIORITY: tuple[PageType, ...] = (
    PageType.HOME,
    PageType.ABOUT,
    PageType.COMPANY,
    PageType.PRODUCTS,
    PageType.PRODUCT,
    PageType.CAREERS,
    PageType.JOBS,
    PageType.LEADERSHIP,
    PageType.TEAM,
)


@dataclass(frozen=True)
class OlostepAction:
    operation: OlostepOperation
    reason: str
    # SCRAPE: the page to render. SEARCH: the query.
    target: str
    page_type: PageType
    gap: SourceGap | None = None


def permitted_hosts(domain: str) -> frozenset[str]:
    """The company's apex and its www alias: the same ROOT_SITE scope the
    crawler keeps to. Never other subdomains."""
    return frozenset({domain, f"www.{domain}"})


def _category(page_type: PageType) -> tuple[PageType, ...]:
    """The page types that answer the same research question as this one."""
    for gap in SEARCH_GAPS:
        if page_type in gap.page_types:
            return gap.page_types
    return (page_type,)


def _useful(doc: CleanDocument, policy: OlostepPolicy) -> bool:
    return doc.clean_text_length >= policy.thin_page_chars and not _editorial(doc.normalized_url)


def _editorial(url: str) -> bool:
    return editorial_type(url) is not None


def plan_actions(
    documents: Iterable[CleanDocument], *, domain: str, policy: OlostepPolicy
) -> list[OlostepAction]:
    docs = list(documents)
    covered = {doc.page_type for doc in docs if _useful(doc, policy)}
    thin = sorted(
        (
            doc
            for doc in docs
            if doc.page_type in SCRAPE_PRIORITY
            and doc.clean_text_length < policy.thin_page_chars
            and not _editorial(doc.normalized_url)
            # A thin job posting next to a readable /careers adds nothing.
            and not covered.intersection(_category(doc.page_type))
        ),
        key=lambda doc: (SCRAPE_PRIORITY.index(doc.page_type), doc.normalized_url),
    )
    scrapes = [
        OlostepAction(
            OlostepOperation.SCRAPE,
            f"thin {doc.page_type.value} page ({doc.clean_text_length} chars)",
            doc.final_url,
            doc.page_type,
        )
        for doc in thin
    ]
    searches = [
        OlostepAction(
            OlostepOperation.SEARCH,
            f"no usable {gap.name} page",
            f"site:{domain} {gap.query_terms}",
            gap.page_types[0],
            gap,
        )
        for gap in SEARCH_GAPS
        if not covered.intersection(gap.page_types)
    ]

    # A thin homepage usually means the whole site renders client-side, so
    # it goes first; then the missing categories; then other thin pages.
    first = [scrapes.pop(0)] if scrapes and scrapes[0].page_type is PageType.HOME else []
    ordered = [
        *first,
        *searches[: policy.max_searches],
        *scrapes[: max(policy.max_scrapes - len(first), 0)],
    ]
    return ordered[: policy.max_calls]


def select_hits(
    hits: Iterable[SearchHit],
    *,
    gap: SourceGap,
    domain: str,
    known_urls: set[str],
    robots_allows: Callable[[str], bool],
    policy: OlostepPolicy,
) -> list[tuple[str, str, PageType]]:
    """(url, normalized_url, page_type) for hits worth fetching: on the
    company's own hosts, http(s) on the default port, no credentials, not
    editorial, of the gap's page type, not already collected, and allowed by
    the site's robots.txt."""
    hosts = permitted_hosts(domain)
    chosen: list[tuple[str, str, PageType]] = []
    for hit in hits:
        parts = urlsplit(hit.url)
        host = (parts.hostname or "").lower().rstrip(".")
        if parts.scheme not in ("http", "https") or host not in hosts:
            continue
        if parts.port is not None or parts.username or parts.password:
            continue
        try:
            normalized = normalize(hit.url)
        except Exception:  # noqa: BLE001 - an unparseable hit is just skipped
            continue
        if normalized in known_urls or _editorial(normalized):
            continue
        page_type = classify(normalized, anchor_text=hit.title)
        if page_type not in gap.page_types:
            continue
        if not robots_allows(parts.path or "/"):
            continue
        chosen.append((hit.url, normalized, page_type))
        known_urls.add(normalized)
        if len(chosen) >= policy.max_hits_per_search:
            break
    return chosen
