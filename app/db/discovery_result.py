"""The only place WebsiteDiscoveryResult touches JSON. Keeps the domain
dataclass free of any (de)serialization concerns - SQLAlchemy sees a plain
dict, the domain layer never imports json or knows about the JSONB
column."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any

from app.domain.website_discovery import (
    SCHEMA_VERSION,
    DiscoveredPage,
    DiscoveryFailureReason,
    DiscoverySource,
    DiscoveryStats,
    DiscoveryWarning,
    PageType,
    SiteScope,
    WebsiteDiscoveryResult,
)


def to_dict(result: WebsiteDiscoveryResult) -> dict[str, Any]:
    payload = asdict(result)
    payload["discovered_at"] = result.discovered_at.isoformat()
    return payload


def from_dict(payload: dict[str, Any]) -> WebsiteDiscoveryResult:
    version = payload.get("schema_version", 1)
    if version != SCHEMA_VERSION:
        raise ValueError(f"unsupported discovery result schema_version: {version!r}")

    stats_payload = payload["stats"]
    stats = DiscoveryStats(
        requests_made=stats_payload["requests_made"],
        homepage_links_seen=stats_payload["homepage_links_seen"],
        sitemaps_seen=stats_payload["sitemaps_seen"],
        sitemap_urls_examined=stats_payload["sitemap_urls_examined"],
        candidates_found=stats_payload["candidates_found"],
        duplicates_removed=stats_payload["duplicates_removed"],
        non_english_pages_dropped=stats_payload.get("non_english_pages_dropped", 0),
        pages_selected=stats_payload["pages_selected"],
        limits_hit=[DiscoveryFailureReason(v) for v in stats_payload["limits_hit"]],
    )

    warnings = [
        DiscoveryWarning(
            code=DiscoveryFailureReason(w["code"]),
            message=w["message"],
            source=DiscoverySource(w["source"]) if w["source"] is not None else None,
            url=w["url"],
        )
        for w in payload["warnings"]
    ]

    pages = [
        DiscoveredPage(
            url=p["url"],
            normalized_url=p["normalized_url"],
            page_type=PageType(p["page_type"]),
            priority=p["priority"],
            discovered_via=DiscoverySource(p["discovered_via"]),
            scope=SiteScope(p["scope"]),
            depth=p["depth"],
            title=p["title"],
            anchor_text=p["anchor_text"],
        )
        for p in payload["pages"]
    ]

    return WebsiteDiscoveryResult(
        domain=payload["domain"],
        root_url=payload["root_url"],
        pages=pages,
        discovered_at=datetime.fromisoformat(payload["discovered_at"]),
        stats=stats,
        warnings=warnings,
        schema_version=version,
    )
