from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class AdminRunItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: str
    domain: str | None
    status: str
    error_code: str | None = None
    created_at: datetime
    completed_at: datetime | None = None


class AdminRunPage(BaseModel):
    items: list[AdminRunItem]
    next_cursor: str | None = None


class AdminSourceItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    domain: str
    provider: str
    source_key: str
    kind: str
    last_fetched_at: datetime | None
    last_fetch_outcome: str | None
    consecutive_failures: int
    paused_at: datetime | None = None


class AdminSourcePage(BaseModel):
    items: list[AdminSourceItem]
    provider_rollup: dict[str, int]
    next_cursor: str | None = None


class AdminOlostepTotals(BaseModel):
    runs: int = 0
    budgeted_requests: int = 0
    requests: int = 0
    cache_hits: int = 0
    cache_hit_rate: float = 0.0
    failures: int = 0
    searches: int = 0
    scrapes: int = 0
    query_searches: int = 0
    resolution_searches: int = 0
    documents_added: int = 0
    documents_replaced: int = 0
    duplicates_skipped: int = 0
    gaps_identified: int = 0
    refused_actions: int = 0


class AdminOlostepWorkload(BaseModel):
    workload: str
    runs: int = 0
    budgeted_requests: int = 0
    requests: int = 0
    cache_hits: int = 0
    failures: int = 0


class AdminOlostepPoint(BaseModel):
    bucket_start: datetime
    research_requests: int = 0
    discovery_requests: int = 0
    cache_hits: int = 0
    failures: int = 0


class AdminOlostepAnalytics(BaseModel):
    totals: AdminOlostepTotals
    by_workload: list[AdminOlostepWorkload]
    daily: list[AdminOlostepPoint]


class AdminStats(BaseModel):
    runs: dict[str, dict[str, int]]
    sources_paused: int
    olostep_requests: int = 0
    extraction_llm_calls: int = 0
    extraction_input_tokens: int = 0
    extraction_output_tokens: int = 0
    cache_hit_rate: float = 0.0
    olostep: AdminOlostepAnalytics


class AdminSourceActionIn(BaseModel):
    confirm: str | None = None


class AdminActionAccepted(BaseModel):
    status: str
    request_id: str | None = None


class AdminCompanySummary(BaseModel):
    domain: str
    latest_research: AdminRunItem | None
    recent_runs: list[AdminRunItem]
    people_count: int
    signals_count: int


AdminStageStatus = Literal["completed", "failed", "running", "pending", "not_reached", "skipped"]


class AdminResearchStage(BaseModel):
    key: str
    label: str
    status: AdminStageStatus
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int | None = None
    stats: dict[str, int | float | bool | str | None] = {}
    warnings: list[str] = []
    notes: list[str] = []


class AdminResearchRunDetail(BaseModel):
    id: UUID
    domain: str
    caller_service: str
    status: str
    attempt: int
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_ms: int | None = None
    stages: list[AdminResearchStage]
