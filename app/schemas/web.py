"""What the agents' web routes take and answer."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


def _http(value: str) -> str:
    if not value.lower().startswith(("http://", "https://")):
        raise ValueError("an http(s) address is required")
    return value


class WebSearchIn(BaseModel):
    query: str = Field(min_length=2, max_length=200)
    max_results: int = Field(default=10, ge=1, le=20)


class WebHit(BaseModel):
    url: str
    title: str | None = None
    description: str | None = None


class WebSearchOut(BaseModel):
    results: list[WebHit]
    providers: list[str]
    # True when no provider could be asked: agents then rely on our own data.
    unavailable: bool = False


class PageIn(BaseModel):
    url: str = Field(max_length=2000)
    _check = field_validator("url")(_http)


class PageOut(BaseModel):
    url: str
    title: str | None = Field(default=None, max_length=300)
    text: str
    outcome: str
    cached: bool = False


MIN_QUOTE_CHARS = 8


def _squashed(value: str) -> str:
    return " ".join(value.split())


class FindingIn(BaseModel):
    kind: Literal["company", "fact"]
    name: str = Field(min_length=1, max_length=200)
    domain: str | None = Field(
        default=None, max_length=253, pattern=r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$"
    )
    quote: str = Field(min_length=MIN_QUOTE_CHARS, max_length=600)
    url: str = Field(max_length=2000)
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    # A company's niche as research read it ("children's book publishing"): a search label.
    industry: str | None = Field(default=None, max_length=80)
    _check = field_validator("url")(_http)

    @field_validator("industry", mode="after")
    @classmethod
    def _tidy_industry(cls, value: str | None) -> str | None:
        return _squashed(value) or None if value else None

    @field_validator("name", mode="after")
    @classmethod
    def _tidy_name(cls, value: str) -> str:
        return _squashed(value)

    @field_validator("quote", mode="after")
    @classmethod
    def _tidy_quote(cls, value: str) -> str:
        tidy = _squashed(value)
        if len(tidy) < MIN_QUOTE_CHARS:
            raise ValueError("a quote is at least a few words")
        return tidy


class FindingsIn(BaseModel):
    findings: list[FindingIn] = Field(max_length=40)


class FindingsOut(BaseModel):
    accepted: int
    rejected: int


class WebProviderStatusOut(BaseModel):
    """One web provider's state in the shared pool. Counts only, never a key."""

    name: str
    can_search: bool
    can_read: bool
    in_search_order: bool
    in_read_order: bool
    keys: int
    keys_out_of_credits: int
    keys_refused: int
    # None when Redis could not say.
    breaker_open: bool | None
    answered_today: int


class WebProvidersOut(BaseModel):
    providers: list[WebProviderStatusOut]
