"""Pure domain types for website discovery. No SQLAlchemy, no httpx - this
module knows nothing about Postgres or the network, so it can be unit
tested and reused by a future crawler without dragging in either."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

SCHEMA_VERSION = 1


class PageType(StrEnum):
    HOME = "home"
    ABOUT = "about"
    COMPANY = "company"
    CAREERS = "careers"
    JOBS = "jobs"
    JOB = "job"
    TEAM = "team"
    LEADERSHIP = "leadership"
    PEOPLE = "people"
    PRODUCT = "product"
    PRODUCTS = "products"
    ENGINEERING = "engineering"
    BLOG = "blog"
    NEWS = "news"
    PRESS = "press"
    CONTACT = "contact"
    CUSTOMERS = "customers"
    SECURITY = "security"
    DOCS = "docs"
    OTHER = "other"


class DiscoverySource(StrEnum):
    ROOT = "root"
    HOMEPAGE = "homepage"
    ROBOTS = "robots"
    SITEMAP = "sitemap"
    SITEMAP_INDEX = "sitemap_index"


class SiteScope(StrEnum):
    """Where a candidate URL sits relative to the resolved canonical root.
    Only ROOT_SITE is ever fetched in this PR - see scope_policy.py."""

    ROOT_SITE = "root_site"
    SAME_ORGANIZATION_SUBDOMAIN = "same_organization_subdomain"
    EXTERNAL = "external"


class DiscoveryFailureReason(StrEnum):
    INVALID_URL = "invalid_url"
    UNSAFE_URL = "unsafe_url"
    DNS_FAILURE = "dns_failure"
    CONNECT_TIMEOUT = "connect_timeout"
    READ_TIMEOUT = "read_timeout"
    REDIRECT_REJECTED = "redirect_rejected"
    TOO_MANY_REDIRECTS = "too_many_redirects"
    RESPONSE_TOO_LARGE = "response_too_large"
    UNSUPPORTED_CONTENT = "unsupported_content"
    MALFORMED_HTML = "malformed_html"
    MALFORMED_ROBOTS = "malformed_robots"
    ROBOTS_DISALLOWED = "robots_disallowed"
    ROBOTS_UNAVAILABLE = "robots_unavailable"
    MALFORMED_SITEMAP = "malformed_sitemap"
    SITEMAP_LIMIT_REACHED = "sitemap_limit_reached"
    DISCOVERY_BUDGET_EXHAUSTED = "discovery_budget_exhausted"


class DiscoveryFatalError(Exception):
    """Raised only when the homepage itself can't be safely resolved or
    fetched - every other source failure is a warning, not this."""

    def __init__(self, reason: DiscoveryFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class DiscoveredPage:
    url: str
    normalized_url: str
    page_type: PageType
    priority: int
    discovered_via: DiscoverySource
    scope: SiteScope
    depth: int = 0
    title: str | None = None
    anchor_text: str | None = None


@dataclass(frozen=True)
class DiscoveryWarning:
    code: DiscoveryFailureReason
    message: str
    source: DiscoverySource | None = None
    url: str | None = None


@dataclass
class DiscoveryStats:
    requests_made: int = 0
    homepage_links_seen: int = 0
    sitemaps_seen: int = 0
    sitemap_urls_examined: int = 0
    candidates_found: int = 0
    duplicates_removed: int = 0
    non_english_pages_dropped: int = 0
    pages_selected: int = 0
    limits_hit: list[DiscoveryFailureReason] = field(default_factory=list)


@dataclass(frozen=True)
class WebsiteDiscoveryResult:
    domain: str
    root_url: str
    pages: list[DiscoveredPage]
    discovered_at: datetime
    stats: DiscoveryStats
    warnings: list[DiscoveryWarning]
    schema_version: int = SCHEMA_VERSION


@dataclass(frozen=True)
class DiscoveryPolicy:
    """Conservative defaults for one discovery run. Not exposed as env
    vars - this is application policy, not operational config."""

    max_total_requests: int = 40
    max_redirects: int = 5
    max_sitemaps: int = 20
    max_sitemap_depth: int = 3
    max_urls_examined: int = 5000
    max_candidates: int = 2000
    max_selected_pages: int = 40
    max_response_bytes: int = 5 * 1024 * 1024
    max_decompressed_bytes: int = 25 * 1024 * 1024
    overall_timeout_seconds: float = 30.0
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    write_timeout_seconds: float = 5.0
    pool_timeout_seconds: float = 5.0
    max_concurrent_sitemap_fetches: int = 4


DEFAULT_POLICY = DiscoveryPolicy()
