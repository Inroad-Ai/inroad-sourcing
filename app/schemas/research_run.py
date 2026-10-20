"""Request/response shapes for the company-research run endpoints."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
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
