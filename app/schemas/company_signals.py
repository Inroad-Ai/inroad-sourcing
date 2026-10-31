"""Request/response shapes for /v1/company-signals (PR #7 Stage 5).

What the read shape guarantees a consumer:
- provenance is never folded into one status: who claims it
  (`claim_source`), what the evidence was checked against
  (`evidence_check`), and `independent_verification` - always
  "unverified"; this schema cannot express anything else;
- the four times stay apart: `event_date` (only with the source's own
  dating phrase), `published_at` (with where it came from),
  `provider_seen_at` (an index's crawl time), and when we observed it;
- `currency` is computed at read time; `is_current` is false whenever
  anything is unknown, and `blockers` says why;
- `coverage` reports each provider's last attempt, so "no signals" can be
  told apart from "could not look"."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field


class SignalRunRequest(BaseModel):
    domain: str = Field(..., min_length=1, max_length=253)
    # Caller-generated idempotency key, opaque to sourcing (as for research runs).
    request_id: str = Field(..., min_length=1, max_length=255)


class RunError(BaseModel):
    code: str
    message: str


class ProviderRunSummary(BaseModel):
    provider: str
    outcome: str
    # collected | reused_this_run | reused_earlier_run | none (schema v2;
    # None in v1 summaries).
    data: str | None = None
    # For reused data: when it was collected.
    data_collected_at: datetime | None = None
    skip_reason: str | None = None
    failure_code: str | None = None
    persistence: str
    persist_error: str | None = None
    duration_ms: int = 0
    stats: dict[str, Any] = Field(default_factory=dict)


class SignalRunSummary(BaseModel):
    schema_version: int
    collection_status: str
    requests_made: int
    providers_collected: int | None = None
    providers_reused: int | None = None
    providers: list[ProviderRunSummary]


class SignalRunResult(BaseModel):
    id: UUID
    request_id: str
    domain: str
    status: Literal["pending", "running", "completed", "failed"]
    # ok | partial | failed once finished; None while pending/running.
    collection_status: str | None = None
    attempt: int
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: RunError | None = None
    summary: SignalRunSummary | None = None


class Provenance(BaseModel):
    claim_source: Literal["company_statement", "third_party_report", "self_posted_third_party_site"]
    evidence_check: Literal[
        "excerpt_in_fetched_page",
        "excerpt_in_fetched_feed",
        "provider_metadata_only",
        "excerpt_in_fetched_post",
    ]
    independent_verification: Literal["unverified"]
    publisher_relation: str
    participant_basis: str
    matched_alias: str | None = None
    provider: str
    source_kind: str
    classifier_version: str


class EventDateView(BaseModel):
    start: date
    precision: str
    basis: str
    # The phrase in the source that dates the event.
    evidence: str


class PublishedAtView(BaseModel):
    value: datetime
    source: str


class SignalDates(BaseModel):
    event_date: EventDateView | None = None
    published_at: PublishedAtView | None = None
    provider_seen_at: datetime | None = None
    first_observed_at: datetime
    last_observed_at: datetime


class SourceRef(BaseModel):
    # Inert data: the URL the claim was observed at. Third-party URLs were
    # never fetched.
    url: str
    publisher_host: str


class EvidenceView(BaseModel):
    kind: str
    # None once purged for retention; the claim keeps its other provenance.
    excerpt: str | None = None
    excerpt_purged: bool
    matched_rule: str
    observed_at: datetime


class LifecycleView(BaseModel):
    status: Literal["active", "invalidated"]
    invalidation_reason: str | None = None
    changed_at: datetime


class CurrencyView(BaseModel):
    freshness: str
    is_current: bool
    blockers: list[str]
    window_days: int
    window_start: date


class SignalView(BaseModel):
    id: UUID
    signal_type: str
    claim_role: str | None = None
    claim_subject: str
    title: str
    description: str | None = None
    counterparty: str | None = None
    provenance: Provenance
    dates: SignalDates
    source: SourceRef
    evidence: list[EvidenceView]
    lifecycle: LifecycleView
    currency: CurrencyView


class ProviderCoverage(BaseModel):
    provider: str
    # `company`: this domain's own collection. `feed`: a source read for every
    # company at once (Hacker News); its state is the feed's, and no signal
    # for this domain means none was found in what the feed read.
    scope: Literal["company", "feed"] = "company"
    last_attempt_at: datetime | None = None
    last_attempt_outcome: str | None = None
    last_failure_code: str | None = None
    last_usable_at: datetime | None = None
    last_complete_at: datetime | None = None


class SignalListResponse(BaseModel):
    domain: str
    generated_at: datetime
    coverage: list[ProviderCoverage]
    signals: list[SignalView]
    limit: int
    next_cursor: str | None = None


class FeedEventDate(BaseModel):
    start: date
    precision: str
    basis: str


class SignalFeedItem(BaseModel):
    """One active signal in the cross-company feed: public facts only."""

    signal_id: UUID
    domain: str
    signal_type: str
    provider: str
    claim_source: str
    title: str
    url: str
    excerpt: str | None = None
    event_date: FeedEventDate | None = None
    published_at: datetime | None = None
    # Assessed at read time; a consumer decides what to do with the rest.
    is_current: bool
    created_at: datetime


class SignalFeedResponse(BaseModel):
    generated_at: datetime
    items: list[SignalFeedItem]
    # The last item's position, or the request's own cursor when the page is
    # empty, so a consumer resumes exactly; null only before anything exists.
    next_cursor: str | None = None
