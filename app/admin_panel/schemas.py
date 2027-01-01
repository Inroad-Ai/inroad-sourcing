"""Responses of the admin routes. inroad-api's admin panel reads these fields."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.schemas.web import WebProviderStatusOut


class QueueOut(BaseModel):
    service: str
    queue: str
    waiting: int
    oldest_waiting_seconds: float | None
    in_progress: int | None
    worker_heartbeat: bool


class StatusOut(BaseModel):
    service: str
    queues: list[QueueOut]


class JobSummaryOut(BaseModel):
    service: str
    function: str
    is_cron: bool
    runs: int = 0
    failed: int = 0
    last_started_at: datetime | None = None
    last_status: str | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None


class JobRunOut(BaseModel):
    id: UUID
    service: str
    function: str
    job_id: str
    job_try: int
    is_cron: bool
    status: str
    enqueued_at: datetime | None
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    # The exception's class name, never its text.
    error: str | None
    summary: None = None


class JobsOut(BaseModel):
    jobs: list[JobSummaryOut]
    recent: list[JobRunOut]
    kept_for: str


class RunErrorOut(BaseModel):
    code: str
    # The code in plain words.
    text: str
    n: int
    last: datetime


class RunReasonOut(RunErrorOut):
    provider: str
    companies: list[str]


class SourceOut(BaseModel):
    key: str
    label: str
    group: str
    # not_scheduled: switched on here, but the running worker does not run it.
    state: Literal["on", "off", "not_scheduled"]
    schedule: str
    runs: int
    succeeded: int
    partial: int
    failed: int
    last_started_at: datetime | None
    last_status: str | None
    last_reason: str | None
    last_reason_text: str | None
    last_counts: dict[str, int]
    last_success_at: datetime | None
    reasons: list[RunErrorOut]


class RunStatsOut(BaseModel):
    table: str
    label: str
    total: int
    succeeded: int
    failed: int
    active: int
    last_success: datetime | None
    last_created: datetime | None
    p50_seconds: float | None
    errors: list[RunErrorOut]
    statuses: dict[str, int]


class RunOut(BaseModel):
    id: UUID
    domain: str | None
    caller_service: str | None
    status: str
    attempt: int
    error_code: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


class RunTableOut(RunStatsOut):
    recent: list[RunOut]


class RunsOut(BaseModel):
    days: int
    tables: list[RunTableOut]


class RegisterOut(BaseModel):
    source: str
    rows: int
    last_at: datetime | None
    unprocessed: int
    with_domain: int


class IntakeOut(BaseModel):
    table: str
    label: str
    rows: int
    last_at: datetime | None
    last_day: int


class InvestorsOut(BaseModel):
    investors: int
    last_at: datetime | None
    not_ok: int


class HnThreadOut(BaseModel):
    thread_id: int
    month: date
    last_poll_kind: str | None
    last_poll_started_at: datetime | None
    last_poll_outcome: str | None
    last_failure_code: str | None
    final_pass_at: datetime | None


class QuotaOut(BaseModel):
    source: str
    period: str
    period_start: date
    used: int
    updated_at: datetime


class RunStatsWithReasonsOut(RunStatsOut):
    reasons: list[RunReasonOut]


class WebUsageDayOut(BaseModel):
    day: date
    name: str
    answered: int


class SourcesOut(BaseModel):
    checked_at: datetime
    flags: dict[str, bool]
    registers: list[RegisterOut]
    intakes: list[IntakeOut]
    investors: InvestorsOut
    hn_threads: list[HnThreadOut]
    quotas: list[QuotaOut]
    web_providers: list[WebProviderStatusOut]
    web_usage: list[WebUsageDayOut]
    web_search_daily_cap: int
    web_search_order: list[str]
    web_read_order: list[str]
    runs_7d: list[RunStatsWithReasonsOut]
    sources_7d: list[SourceOut]


class CompanyItemOut(BaseModel):
    domain: str
    names: list[str]
    sources: list[str]
    country: str | None
    hiring: bool


class CompaniesOut(BaseModel):
    items: list[CompanyItemOut]
    next_cursor: str | None


class SourceFreshnessOut(BaseModel):
    key: str
    rows: int
    last_at: datetime | None


class ResearchRunOut(BaseModel):
    id: UUID
    status: str
    attempt: int
    error_code: str | None
    caller_service: str
    created_at: datetime
    completed_at: datetime | None


class PostingsOut(BaseModel):
    open: int
    closed: int
    last_seen: datetime | None
    last_scan: datetime | None
    last_scan_outcome: str | None


class EvidenceOut(BaseModel):
    signal_type: str
    title: str
    claim_source: str
    evidence_check: str
    lifecycle_status: str
    first_observed_at: datetime
    last_observed_at: datetime


class CompanyOut(BaseModel):
    domain: str
    names: list[str]
    lead_sources: list[str]
    open_jobs: int
    signals: int
    sources: list[SourceFreshnessOut]
    research_runs: list[ResearchRunOut]
    postings: PostingsOut
    conflicting_domains: list[str]
    evidence: list[EvidenceOut]
