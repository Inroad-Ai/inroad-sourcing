"""Response shape for a run's job-ingestion summary (counts and outcomes
only - the jobs themselves are not exposed by this service yet)."""

from __future__ import annotations

from pydantic import BaseModel


class BoardReportSchema(BaseModel):
    provider: str
    region: str
    token: str
    outcome: str
    reason: str | None = None
    persistence: str
    persistence_error: str | None = None  # absent in summaries written before this field
    entries_seen: int
    jobs_normalized: int
    dropped_malformed: int
    requests_made: int
    jobs_closed: int
    absence_counted: bool


class JobsSummarySchema(BaseModel):
    schema_version: int
    status: str
    boards_skipped: int
    boards: list[BoardReportSchema]
