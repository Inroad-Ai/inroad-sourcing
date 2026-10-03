"""API response shape for a persisted WebsiteDiscoveryResult. Mirrors the
domain dataclasses in app/domain/website_discovery.py field for field -
this is the API-facing contract, kept separate so a domain-model change
doesn't silently change the public response shape."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from app.domain.website_discovery import (
    DiscoveryFailureReason,
    DiscoverySource,
    PageType,
    SiteScope,
)


class DiscoveredPageSchema(BaseModel):
    url: str
    normalized_url: str
    page_type: PageType
    priority: int
    discovered_via: DiscoverySource
    scope: SiteScope
    depth: int
    title: str | None = None
    anchor_text: str | None = None


class DiscoveryWarningSchema(BaseModel):
    code: DiscoveryFailureReason
    message: str
    source: DiscoverySource | None = None
    url: str | None = None


class DiscoveryStatsSchema(BaseModel):
    requests_made: int
    homepage_links_seen: int
    sitemaps_seen: int
    sitemap_urls_examined: int
    candidates_found: int
    duplicates_removed: int
    pages_selected: int
    limits_hit: list[DiscoveryFailureReason]


class WebsiteDiscoveryResultSchema(BaseModel):
    schema_version: int
    domain: str
    root_url: str
    pages: list[DiscoveredPageSchema]
    discovered_at: datetime
    stats: DiscoveryStatsSchema
    warnings: list[DiscoveryWarningSchema]
