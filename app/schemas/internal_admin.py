from __future__ import annotations

from datetime import datetime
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


class AdminStats(BaseModel):
    runs: dict[str, dict[str, int]]
    sources_paused: int
    olostep_requests: int = 0
    extraction_llm_calls: int = 0
    extraction_input_tokens: int = 0
    extraction_output_tokens: int = 0
    cache_hit_rate: float = 0.0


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
