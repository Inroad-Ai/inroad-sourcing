"""API response shape for a persisted crawl summary. Deliberately bounded -
never includes clean_text or any document body. Mirrors
app/db/crawl_result.py's to_summary_dict field for field."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.domain.website_crawl import CrawlFailureReason


class CrawlWarningSchema(BaseModel):
    code: CrawlFailureReason
    message: str
    url: str | None = None


class CrawlStatsSchema(BaseModel):
    planned_pages: int
    attempted_pages: int
    fetched_pages: int
    failed_pages: int
    blocked_by_robots: int
    blocked_by_scope: int
    duplicate_urls: int
    duplicate_content: int
    second_hop_candidates: int
    second_hop_selected: int
    total_raw_bytes: int
    total_clean_chars: int
    requests_made: int
    limits_hit: list[CrawlFailureReason]


class CrawlSummarySchema(BaseModel):
    schema_version: int
    document_count: int
    started_at: datetime
    completed_at: datetime
    stats: CrawlStatsSchema
    warnings: list[CrawlWarningSchema]
    # Olostep gap-filling usage for the run, when it ran.
    augmentation: dict[str, Any] | None = None
