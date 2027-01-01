"""Request/response shapes for /v1/company-discovery. The request is
structured and deliberately small: no free text, no profile, nothing that
identifies a person."""

from __future__ import annotations

import re
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.schemas.research_run import ResearchRunError, ResearchRunStatus

# Refuses an email, a URL, a phone number or other identifying text in a
# criteria field - the caller must generalize before asking.
_IDENTIFYING = re.compile(
    r"@|https?://|www\.|\d{6,}|\+\d{2,}|(?:\d[\s().-]*){7,}"  # emails, URLs, phone numbers
    r"|[\w-]\.[a-z]{2,}/|\b(?:linkedin|github|gitlab|twitter|x)\.com\b",  # profile links
    re.IGNORECASE,
)
_ALLOWED = re.compile(r"^[\w .,'/&()+#-]+$")


def _criteria(values: list[str], max_chars: int) -> list[str]:
    cleaned: list[str] = []
    for value in values:
        text = " ".join(value.split())
        if not text:
            continue
        if len(text) > max_chars or _IDENTIFYING.search(text) or not _ALLOWED.match(text):
            raise ValueError("criteria must be short, generic terms")
        if text.lower() not in (c.lower() for c in cleaned):
            cleaned.append(text)
    return cleaned


class CompanyDiscoveryRequest(BaseModel):
    request_id: str = Field(..., min_length=1, max_length=255)
    roles: list[str] = Field(..., min_length=1, max_length=4)
    keywords: list[str] = Field(default_factory=list, max_length=6)
    role_skills: list[list[str]] = Field(default_factory=list, max_length=4)
    # A city, then optionally its country.
    locations: list[str] = Field(default_factory=list, max_length=2)
    remote: bool = False
    onsite: bool = False
    relocation: bool = False
    relocation_places: list[str] = Field(default_factory=list, max_length=8)
    # More for a caller who has seen the best ones already.
    max_candidates: int = Field(default=10, ge=1, le=60)
    exclude_domains: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("roles")
    @classmethod
    def _roles(cls, value: list[str]) -> list[str]:
        cleaned = _criteria(value, 80)
        if not cleaned:
            raise ValueError("at least one role is required")
        return cleaned

    @field_validator("keywords")
    @classmethod
    def _keywords(cls, value: list[str]) -> list[str]:
        return _criteria(value, 40)

    @field_validator("role_skills")
    @classmethod
    def _role_skills(cls, value: list[list[str]]) -> list[list[str]]:
        if any(len(skills) > 2 for skills in value):
            raise ValueError("at most two skills per role")
        return [_criteria(skills, 40) for skills in value]

    @field_validator("locations", "relocation_places")
    @classmethod
    def _locations(cls, value: list[str]) -> list[str]:
        return _criteria(value, 60)


class DiscoveryEvidence(BaseModel):
    url: str
    title: str | None = None
    snippet: str | None = None


class DiscoveredPosting(BaseModel):
    """Read from the company's own ATS board during discovery: still listed
    when the run finished."""

    title: str
    url: str
    locations: list[str] = Field(default_factory=list)
    # ISO 3166-1 alpha-2, the board's own country field or the country a
    # location names
    country: str | None = None
    # remote | hybrid | onsite | None (not stated)
    workplace_type: str | None = None
    employment_type: str | None = None
    posted_at: datetime | None = None
    # The first location's city when it reads "City, Region", else None.
    city: str | None = None
    # The posting text cut to 2000 characters, for skill matching.
    description: str | None = None
    # offered | not_offered | not_stated: what the posting text says
    visa_sponsorship: str = "not_stated"
    relocation_support: str = "not_stated"


class CompanyEvidence(BaseModel):
    # offered | not_offered | not_stated, from the company's other postings,
    # its Hacker News hiring posts or its careers page
    visa_sponsorship: str = "not_stated"
    relocation_support: str = "not_stated"
    url: str | None = None
    # On the UK register of licensed sponsors (UK postings only; null when
    # not checked). A label, never proof of an offer.
    uk_licensed_sponsor: bool | None = None


class DiscoveredCompany(BaseModel):
    domain: str
    company_name: str | None = None
    # ats_board | company_site | job_board | search_title | index
    source: str
    # How the domain was proven to own the board: known_board |
    # careers_page_link | board_site_link | site_link | posting_link |
    # careers_page_posting | domain_check
    resolution: str
    # high for a board proof; medium for a domain_check (a site that answers,
    # no open role verified).
    confidence: str
    # ats_proof (a posting read from the company's own board) | domain_check
    # (a register lead whose site answered; posting is null).
    verified_via: str | None = None
    # Which search found it: index | ats_search | register (null: open web).
    origin: str | None = None
    ats_provider: str | None = None
    # The page that proved the domain, when one did.
    proof_url: str | None = None
    role_titles: list[str] = Field(default_factory=list)
    posting: DiscoveredPosting | None = None
    # Other open postings on the same board for the requested roles.
    alternatives: list[DiscoveredPosting] = Field(default_factory=list)
    # Relocation requests only: what the company says beyond this posting.
    company_evidence: CompanyEvidence | None = None
    evidence: list[DiscoveryEvidence] = Field(default_factory=list)


class CompanyDiscoveryResult(BaseModel):
    id: UUID
    request_id: str
    status: ResearchRunStatus
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: ResearchRunError | None = None
    candidates: list[DiscoveredCompany] = Field(default_factory=list)
    # While the run goes: the companies proven so far, in the order they passed.
    partial_candidates: list[DiscoveredCompany] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    hits_seen: int = 0
    rejected: dict[str, int] = Field(default_factory=dict)
    usage: dict | None = None
    warnings: list[str] = Field(default_factory=list)
    # Per-stage wall time: [{stage, at_ms, ms, ...}], in completion order.
    timings: list[dict] = Field(default_factory=list)
