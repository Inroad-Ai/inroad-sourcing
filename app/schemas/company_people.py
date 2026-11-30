"""Request/response shapes for /v1/company-people (PR #8 Stage 5,
docs/people/DESIGN.md sections 5.5, 7A and 11.3).

What these shapes cannot carry, by construction: identity keys (name,
title or value keys), HMACs, key versions, attestation or fetch-receipt
values, excerpt hashes, provider internals, page bodies, biographies, or a
vendor source. `verification` can only be "unverified"; `origin` only one
of the first-party page origins. Every model forbids extra fields, so a
future column cannot leak into a response by being added to a row.

Run status carries no personal data at all: ids, domain, states, codes and
times. Reads are "observed on the company's own site at these times",
never "is"."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.people import MAX_EXCERPT_CHARS

ChannelOriginValue = Literal["page_mailto", "page_text", "page_jsonld", "page_link"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PeopleRunRequest(_Strict):
    domain: str = Field(..., min_length=1, max_length=253)
    # Caller-generated idempotency key, scoped to the calling service.
    request_id: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


class PeopleRunError(_Strict):
    code: str
    message: str


class PeopleRunResult(_Strict):
    id: UUID
    request_id: str
    domain: str
    status: Literal["pending", "running", "completed", "failed"]
    collection_status: str | None = None
    attempt: int
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: PeopleRunError | None = None


class Currency(_Strict):
    currency: Literal["current"]
    observed_window_days: int


class Evidence(_Strict):
    page_url: str
    observed_at: datetime
    method: str
    excerpt: str = Field(..., max_length=MAX_EXCERPT_CHARS)


class Channel(_Strict):
    kind: Literal["email", "profile_link"]
    value: str
    origin: ChannelOriginValue
    verification: Literal["unverified"] = "unverified"
    first_observed_at: datetime
    last_observed_at: datetime
    currency: Currency
    evidence: list[Evidence]


class Role(_Strict):
    title: str
    function: str
    seniority: str
    lexicon_version: str
    title_conflict: bool
    first_observed_at: datetime
    last_observed_at: datetime
    currency: Currency
    evidence: list[Evidence]


class Affiliation(_Strict):
    kind: Literal["staff", "board", "advisor"]
    first_observed_at: datetime
    last_observed_at: datetime
    currency: Currency
    roles: list[Role]
    evidence: list[Evidence]


class PersonView(_Strict):
    id: UUID
    display_name: str
    listing_status: Literal["listed"]
    affiliations: list[Affiliation]
    channels: list[Channel]


class Coverage(_Strict):
    """What the last collection attempt for one provider did. Consumers map
    these to user-facing states, so the values are a contract.

    `last_attempt_outcome` (PeopleProviderOutcome, recorded values only):
      - "succeeded": every candidate page was read; zero people means pages
        were read and nobody is listed.
      - "no_sources": no candidate page passed revalidation; nothing was read.
      - "partial": some pages were read, some failed.
      - "failed": the attempt could not look (see `last_failure_code`).
      - None: never attempted.
    `last_failure_code` is a PeopleFailureCode when the attempt was partial or
    failed, else None.
    """

    provider: str
    last_attempt_at: datetime | None = None
    last_attempt_outcome: str | None = None
    last_failure_code: str | None = None
    last_usable_at: datetime | None = None
    last_complete_at: datetime | None = None


class CompanyPeopleResponse(_Strict):
    domain: str
    generated_at: datetime
    notice: str
    coverage: list[Coverage]
    people: list[PersonView]
    # Role inboxes (press@, careers@...). First page only.
    company_channels: list[Channel]
    limit: int
    next_cursor: str | None = None
