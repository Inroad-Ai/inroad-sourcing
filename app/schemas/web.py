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
    title: str | None = None
    text: str
    outcome: str
    cached: bool = False


class FindingIn(BaseModel):
    kind: Literal["company", "fact"]
    name: str = Field(min_length=1, max_length=200)
    domain: str | None = Field(default=None, max_length=253)
    quote: str = Field(min_length=8, max_length=600)
    url: str = Field(max_length=2000)
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    _check = field_validator("url")(_http)


class FindingsIn(BaseModel):
    findings: list[FindingIn] = Field(max_length=40)


class FindingsOut(BaseModel):
    accepted: int
    rejected: int
