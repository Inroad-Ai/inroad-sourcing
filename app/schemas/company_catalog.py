from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel


class CompanySummary(BaseModel):
    domain: str
    name: str
    sources: list[str]
    country: str | None
    industry: str | None
    open_jobs: int


class CompanySearchResponse(BaseModel):
    items: list[CompanySummary]
    next_cursor: str | None


class OpenJob(BaseModel):
    title: str
    source_url: str
    locations: list[str]
    workplace_type: str | None
    country: str | None
    posted_at: datetime | None


class JobHit(OpenJob):
    domain: str


class JobSearchResponse(BaseModel):
    items: list[JobHit]


class Lead(BaseModel):
    source: str
    company_name: str
    country: str | None
    region: str | None
    industry_hint: str | None
    discovered_at: datetime


class SignalSummary(BaseModel):
    signal_type: str
    title: str | None
    event_date: date | None
    created_at: datetime


class CompanyRecord(BaseModel):
    domain: str
    names: list[str]
    leads: list[Lead]
    open_jobs: list[OpenJob]
    signals: list[SignalSummary]
