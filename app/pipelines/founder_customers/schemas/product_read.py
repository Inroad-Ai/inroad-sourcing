"""Request/response shapes for /v1/product-reads: read a founder's own
website and suggest the Your product rows. Every suggested value carries
the page and the exact words it came from; a value without them is left
out, never guessed."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas.research_run import ResearchRunError, ResearchRunStatus


class ProductReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]
    website: Annotated[str, StringConstraints(strip_whitespace=True, min_length=4, max_length=500)]

    @field_validator("website")
    @classmethod
    def _http(cls, value: str) -> str:
        if not value.lower().startswith(("http://", "https://")):
            value = "https://" + value
        return value


class Sourced(BaseModel):
    """A value with the page it is on and the words that show it. Empty quote
    and url: Introlee's own judgement, shown as inferred."""

    value: str
    quote: str
    url: str


class SuggestedSegment(BaseModel):
    name: str
    why: str
    quote: str
    url: str


class ReadPage(BaseModel):
    url: str
    title: str | None = None
    page_type: str


class ProductSuggestion(BaseModel):
    name: Sourced | None = None
    one_liner: Sourced | None = None
    description: Sourced | None = None
    category: Sourced | None = None
    kind: Literal["software", "physical", "service"] | None = None
    price: Sourced | None = None
    features: list[Sourced] = Field(default_factory=list)
    works_with: list[Sourced] = Field(default_factory=list)
    who_pays: list[Sourced] = Field(default_factory=list)
    strongest_claim: Sourced | None = None
    customers_named: list[Sourced] = Field(default_factory=list)
    segments: list[SuggestedSegment] = Field(default_factory=list)


class ProductReadResult(BaseModel):
    id: UUID
    request_id: str
    website: str
    status: ResearchRunStatus
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: ResearchRunError | None = None
    product: ProductSuggestion | None = None
    pages: list[ReadPage] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    usage: dict[str, int] | None = None
