"""The only place a WebsiteCrawlResult summary touches JSON. Mirrors
app/db/discovery_result.py's to_dict/from_dict boundary. Only the summary
(stats, warnings, timestamps) is persisted here, in
sourcing.research_runs.crawl_summary - the documents themselves (with
their clean_text) live in sourcing.source_documents, never duplicated into
this JSONB blob."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.domain.website_crawl import (
    CRAWL_SCHEMA_VERSION,
    CrawlFailureReason,
    CrawlStats,
    CrawlWarning,
    WebsiteCrawlResult,
)


def to_summary_dict(result: WebsiteCrawlResult) -> dict[str, Any]:
    return {
        "schema_version": result.schema_version,
        "document_count": len(result.documents),
        "started_at": result.started_at.isoformat(),
        "completed_at": result.completed_at.isoformat(),
        "stats": {
            "planned_pages": result.stats.planned_pages,
            "attempted_pages": result.stats.attempted_pages,
            "fetched_pages": result.stats.fetched_pages,
            "failed_pages": result.stats.failed_pages,
            "blocked_by_robots": result.stats.blocked_by_robots,
            "blocked_by_scope": result.stats.blocked_by_scope,
            "duplicate_urls": result.stats.duplicate_urls,
            "duplicate_content": result.stats.duplicate_content,
            "second_hop_candidates": result.stats.second_hop_candidates,
            "second_hop_selected": result.stats.second_hop_selected,
            "total_raw_bytes": result.stats.total_raw_bytes,
            "total_clean_chars": result.stats.total_clean_chars,
            "requests_made": result.stats.requests_made,
            "limits_hit": [reason.value for reason in result.stats.limits_hit],
        },
        "warnings": [
            {"code": w.code.value, "message": w.message, "url": w.url} for w in result.warnings
        ],
        **({"augmentation": result.augmentation} if result.augmentation is not None else {}),
    }


def from_summary_dict(payload: dict[str, Any]) -> dict[str, Any]:
    """Reconstructs the summary fields (not a full WebsiteCrawlResult,
    which also needs `documents` - callers that need the documents read
    them from sourcing.source_documents via app/db/source_document.py)."""
    version = payload.get("schema_version", 1)
    if version != CRAWL_SCHEMA_VERSION:
        raise ValueError(f"unsupported crawl summary schema_version: {version!r}")

    stats_payload = payload["stats"]
    stats = CrawlStats(
        planned_pages=stats_payload["planned_pages"],
        attempted_pages=stats_payload["attempted_pages"],
        fetched_pages=stats_payload["fetched_pages"],
        failed_pages=stats_payload["failed_pages"],
        blocked_by_robots=stats_payload["blocked_by_robots"],
        blocked_by_scope=stats_payload["blocked_by_scope"],
        duplicate_urls=stats_payload["duplicate_urls"],
        duplicate_content=stats_payload["duplicate_content"],
        second_hop_candidates=stats_payload["second_hop_candidates"],
        second_hop_selected=stats_payload["second_hop_selected"],
        total_raw_bytes=stats_payload["total_raw_bytes"],
        total_clean_chars=stats_payload["total_clean_chars"],
        requests_made=stats_payload["requests_made"],
        limits_hit=[CrawlFailureReason(v) for v in stats_payload["limits_hit"]],
    )
    warnings = [
        CrawlWarning(code=CrawlFailureReason(w["code"]), message=w["message"], url=w["url"])
        for w in payload["warnings"]
    ]
    return {
        "schema_version": version,
        "document_count": payload["document_count"],
        "started_at": datetime.fromisoformat(payload["started_at"]),
        "completed_at": datetime.fromisoformat(payload["completed_at"]),
        "stats": stats,
        "warnings": warnings,
        "augmentation": payload.get("augmentation"),
    }
