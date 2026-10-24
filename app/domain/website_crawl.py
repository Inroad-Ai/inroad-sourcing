"""Pure domain types for controlled website crawling. No SQLAlchemy, no
httpx, no Redis, no arq - same contract as app/domain/website_discovery.py,
reusable/testable in isolation.

CrawlProvenance is intentionally distinct from
app.domain.website_discovery.DiscoverySource: DiscoverySource describes how
*discovery* (PR #3) found a candidate (root/homepage/robots/sitemap).
A crawl target found by following a link on a page this crawl itself
fetched is neither of those - it was found by crawling, not by discovery,
and must not be mislabeled as DiscoverySource.HOMEPAGE."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from app.domain.job_board import DiscoveredBoard
from app.domain.website_discovery import PageType, SiteScope

CRAWL_SCHEMA_VERSION = 1


class CrawlFailureReason(StrEnum):
    ROBOTS_DISALLOWED = "robots_disallowed"
    FETCH_FAILED = "fetch_failed"
    UNSUPPORTED_CONTENT = "unsupported_content"
    RESPONSE_TOO_LARGE = "response_too_large"
    CLEANING_FAILED = "cleaning_failed"
    DUPLICATE_CONTENT = "duplicate_content"
    CRAWL_BUDGET_EXHAUSTED = "crawl_budget_exhausted"
    CRAWL_DEADLINE_EXCEEDED = "crawl_deadline_exceeded"
    CANONICAL_OUT_OF_SCOPE = "canonical_out_of_scope"


class CrawlProvenance(StrEnum):
    """Where a CrawlTarget came from, truthfully."""

    DISCOVERY_SEED = "discovery_seed"  # planner selected it from WebsiteDiscoveryResult
    CRAWLED_PAGE = "crawled_page"  # found via a link on a page this crawl itself fetched


@dataclass(frozen=True)
class CrawlPolicy:
    """Conservative defaults for one crawl run. Plain dataclass, not
    pydantic Settings - same precedent as DiscoveryPolicy
    (app/domain/website_discovery.py): application policy, not operational
    config."""

    max_pages: int = 30
    max_depth: int = 2  # 0 = discovery seeds, 1/2 = second-hop
    max_total_requests: int = 60
    max_concurrency: int = 5  # fixed worker-pool size, not a gather-over-frontier cap
    per_host_concurrency: int = 3
    max_redirects: int = 5
    overall_timeout_seconds: float = 60.0
    per_page_timeout_seconds: float = 10.0
    max_response_bytes: int = 5 * 1024 * 1024
    max_decompressed_bytes: int = 25 * 1024 * 1024
    # Storage/processing bound ONLY - not an LLM prompt budget. PR #5 owns
    # extraction-aware document selection/chunking against the full
    # original_clean_text_length signal; this value exists purely to keep
    # one document from unboundedly growing a Postgres row.
    max_clean_text_chars: int = 50_000
    per_category_page_cap: int = 8
    second_hop_max_candidates: int = 100  # hard cap on queued second-hop work
    second_hop_max_selected: int = 10
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    write_timeout_seconds: float = 5.0
    pool_timeout_seconds: float = 5.0
    respect_robots: bool = True


DEFAULT_CRAWL_POLICY = CrawlPolicy()


@dataclass(frozen=True)
class CrawlTarget:
    """One page the planner/crawler intends to fetch, before fetching
    happens."""

    url: str
    normalized_url: str
    page_type: PageType
    priority: int
    discovered_via: CrawlProvenance
    scope: SiteScope
    depth: int
    parent_url: str | None = None  # the page this URL was found on (None for seeds)


@dataclass(frozen=True)
class FetchedDocument:
    """Raw fetch outcome for one CrawlTarget, pre-cleaning. HTTP metadata
    kept deliberately narrow - raw_size_bytes/etag/last_modified only,
    never arbitrary response headers. No conditional-request logic yet;
    these fields exist so a future PR can add If-None-Match/
    If-Modified-Since without a FetchedDocument shape change."""

    url: str
    final_url: str
    normalized_url: str
    status_code: int
    content_type: str | None
    raw_body: bytes
    raw_size_bytes: int
    etag: str | None
    last_modified: str | None  # raw header string, unparsed - no freshness logic yet
    fetched_at: datetime
    depth: int
    page_type: PageType
    parent_url: str | None


@dataclass(frozen=True)
class CleanDocument:
    """Post-cleaning, persistence-ready representation. No raw HTML."""

    url: str
    final_url: str
    normalized_url: str
    canonical_url: str | None
    page_type: PageType
    depth: int
    http_status: int
    content_type: str | None
    fetched_at: datetime
    raw_size_bytes: int
    etag: str | None
    last_modified: str | None
    raw_content_hash: str  # sha256(raw_body) - exact-duplicate detection
    clean_content_hash: str  # sha256(normalized clean text, pre-truncation)
    clean_text: str  # possibly truncated, bounded storage copy
    clean_text_length: int  # len(clean_text) - the STORED (possibly truncated) length
    original_clean_text_length: int  # len of the full text before any truncation
    truncated: bool
    title: str | None
    description: str | None
    language: str | None
    parent_url: str | None
    duplicate_of_urls: list[str] = field(default_factory=list)
    # Other normalized_urls in this same crawl run whose clean_content_hash
    # matched this document's - this CleanDocument is the single surviving
    # copy, and these are the aliases deduplicated into it. Provenance is
    # preserved on the survivor, never thrown away.
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CrawlWarning:
    code: CrawlFailureReason
    message: str
    url: str | None = None


@dataclass
class CrawlStats:
    planned_pages: int = 0
    attempted_pages: int = 0
    fetched_pages: int = 0
    failed_pages: int = 0
    blocked_by_robots: int = 0
    blocked_by_scope: int = 0
    duplicate_urls: int = 0
    duplicate_content: int = 0
    second_hop_candidates: int = 0
    second_hop_selected: int = 0
    total_raw_bytes: int = 0
    total_clean_chars: int = 0
    requests_made: int = 0
    limits_hit: list[CrawlFailureReason] = field(default_factory=list)


@dataclass(frozen=True)
class WebsiteCrawlResult:
    domain: str
    root_url: str
    documents: list[CleanDocument]
    started_at: datetime
    completed_at: datetime
    stats: CrawlStats
    warnings: list[CrawlWarning]
    schema_version: int = CRAWL_SCHEMA_VERSION
    # ATS boards linked from pages this crawl fetched. In-memory input for
    # job ingestion; not part of the persisted crawl summary.
    board_references: list[DiscoveredBoard] = field(default_factory=list)
    # What the Olostep gap-filling step did (OlostepUsage.to_dict()), when it
    # ran. Persisted in the crawl summary; None when Olostep was off.
    augmentation: dict | None = None
