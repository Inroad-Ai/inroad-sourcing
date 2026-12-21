from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.pipelines.job_seeker.core import policy
from app.pipelines.job_seeker.core.evidence import EvidenceType, Tier


def _clean(values: list[str], *, max_chars: int) -> list[str]:
    kept: list[str] = []
    for value in values:
        text = " ".join(str(value).split())
        if not text:
            continue
        # The request is public-data only: nothing that identifies a person.
        if "@" in text or "://" in text:
            raise ValueError("must not hold an email address or a link")
        if len(text) > max_chars:
            raise ValueError(f"each entry must be at most {max_chars} characters")
        if text.lower() not in (k.lower() for k in kept):
            kept.append(text)
    return kept


class OpportunityRequest(BaseModel):
    roles: list[str] = Field(min_length=1, max_length=policy.SEARCH_MAX_ROLES)
    keywords: list[str] = Field(default_factory=list, max_length=policy.SEARCH_MAX_KEYWORDS)
    locations: list[str] = Field(default_factory=list, max_length=policy.SEARCH_MAX_LOCATIONS)
    remote: bool = False
    onsite: bool = False
    relocation: bool = False
    relocation_places: list[str] = Field(
        default_factory=list, max_length=policy.SEARCH_MAX_RELOCATION_PLACES
    )
    include_early: bool = False
    limit: int = Field(default=policy.SEARCH_DEFAULT_LIMIT, ge=1, le=policy.SEARCH_MAX_LIMIT)

    @field_validator("roles")
    @classmethod
    def _roles(cls, values: list[str]) -> list[str]:
        cleaned = _clean(values, max_chars=80)
        if not cleaned:
            raise ValueError("give at least one role")
        return cleaned

    @field_validator("keywords")
    @classmethod
    def _keywords(cls, values: list[str]) -> list[str]:
        return _clean(values, max_chars=40)

    @field_validator("locations", "relocation_places")
    @classmethod
    def _places(cls, values: list[str]) -> list[str]:
        return _clean(values, max_chars=60)


class EvidenceOut(BaseModel):
    evidence_type: EvidenceType
    tier: Tier
    source: str
    title: str
    url: str | None
    excerpt: str | None
    locations: list[str]
    countries: list[str]
    workplace_type: str | None
    event_at: datetime | None
    observed_at: datetime


class OpportunityOut(BaseModel):
    domain: str
    company_name: str | None
    # The strongest evidence's tier: what the company should be called.
    tier: Tier
    score: float
    countries: list[str]
    evidence: list[EvidenceOut]


class OpportunityResponse(BaseModel):
    items: list[OpportunityOut]
    searched_at: datetime


class CoverageRow(BaseModel):
    # Empty: evidence whose country is not known.
    country: str
    tier: Tier
    companies: int
    evidence: int


class CoverageResponse(BaseModel):
    rows: list[CoverageRow]
    # How far each projection has read its source (an old date means behind).
    positions: dict[str, datetime]
    checked_at: datetime
