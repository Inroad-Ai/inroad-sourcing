"""Request/response shapes for the company-research run endpoints."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.extraction import ExtractionSummarySchema
from app.schemas.jobs import JobsSummarySchema
from app.schemas.website_crawl import CrawlSummarySchema
from app.schemas.website_discovery import WebsiteDiscoveryResultSchema


class ResearchRunStatus(StrEnum):
    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"


class CompanyResearchRequest(BaseModel):
    domain: str = Field(..., min_length=1, max_length=253)
    # Caller-generated correlation/idempotency id. Opaque: sourcing does not
    # assume any particular format.
    request_id: str = Field(..., min_length=1, max_length=255)
    # Freshness reuse. Unset: the run for this request_id, as before. Set: a
    # completed run of the same caller for the same domain finished within
    # this many seconds is returned instead of a new one, and so is a run
    # still pending or running. 0 is a forced refresh: only an in-flight run
    # is reused. Quotas apply either way.
    max_age_seconds: int | None = Field(default=None, ge=0, le=30 * 24 * 3600)


class ResearchRunError(BaseModel):
    code: str
    message: str


class CompanyResearchResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    request_id: str
    domain: str
    status: ResearchRunStatus
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: ResearchRunError | None = None
    discovery: WebsiteDiscoveryResultSchema | None = None
    crawl: CrawlSummarySchema | None = None
    extraction: ExtractionSummarySchema | None = None
    jobs: JobsSummarySchema | None = None
    # True when this answer is an earlier run reused under max_age_seconds;
    # its request_id is that run's own.
    reused: bool = False
    # Step by step while running: site, jobs, facts, each with a status
    # ("running", "done") and a count where one applies.
    progress: dict[str, Any] | None = None


class ResearchSourceDocument(BaseModel):
    """A page the run fetched. No page text: evidence carries the excerpts."""

    id: UUID
    url: str
    page_type: str
    title: str | None = None
    fetched_at: datetime
    # "crawler" (first-party fetch) or "olostep" (rendered through Olostep).
    acquired_via: str = "crawler"


class ResearchEvidence(BaseModel):
    source_document_id: UUID
    source_url: str
    excerpt: str
    start_offset: int | None = None
    end_offset: int | None = None


class ResearchFact(BaseModel):
    id: UUID
    fact_type: str
    identity_key: str
    value: dict
    extractor: str
    provider: str
    model: str
    evidence: list[ResearchEvidence]


class CompanyResearchResults(BaseModel):
    """A completed run's facts with their evidence, and the pages behind them."""

    run_id: UUID
    domain: str
    status: ResearchRunStatus
    completed_at: datetime | None = None
    documents: list[ResearchSourceDocument]
    facts: list[ResearchFact]
