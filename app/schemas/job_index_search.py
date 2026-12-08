from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field


class JobIndexSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roles: list[str] = Field(default_factory=list, max_length=5)
    keywords: list[str] = Field(default_factory=list, max_length=8)
    city: str | None = Field(default=None, max_length=80)
    country: str | list[str] | None = None
    remote: bool | None = None
    max_results: int = Field(default=20, ge=1, le=50)
    max_age_days: int = Field(default=7, ge=1, le=90)


class JobIndexSearchResult(BaseModel):
    domain: str
    title: str
    url: str
    provider: str | None = None
    posting_date: date | None = None
    city: str | None = None
    country: str | None = None
    workplace_type: str | None = None
    description_snippet: str | None = None


class JobIndexSearchResponse(BaseModel):
    results: list[JobIndexSearchResult]
