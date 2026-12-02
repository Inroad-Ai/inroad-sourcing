"""Response shapes for /v1/jobs/feed: open ATS postings across every
company, for a consumer that matches them against its own data. Public
posting fields only, as everywhere here; no caller or user data."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel


class JobFeedItem(BaseModel):
    job_id: UUID
    # The company whose own site linked the board this posting sits on.
    domain: str
    provider: str
    board_token: str
    external_id: str
    title: str
    url: str
    locations: list[str]
    workplace_type: str | None
    department: str | None
    employment_type: str | None
    country: str | None
    # When the provider says it was posted; absent on boards that omit it.
    posted_at: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    # The posting's own text. Null when the board publishes none, or the
    # scan's budget ran out before reading it.
    description: str | None


class JobFeedResponse(BaseModel):
    generated_at: datetime
    items: list[JobFeedItem]
    # The last item's position; the request's own cursor when the page is
    # empty, so a consumer resumes exactly.
    next_cursor: str | None
