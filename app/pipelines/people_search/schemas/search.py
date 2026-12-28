"""Request and response shapes for /v1/people-searches. The request says who
to meet and why. It names no user: no user id, no user name, and an email
address anywhere in it is refused."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.pipelines.people_search.schemas.plan import SearchPlan
from app.schemas.research_run import ResearchRunError, ResearchRunStatus

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
SourceKind = Literal["company_site", "event", "article", "list", "github"]


class Employer(BaseModel):
    """The one company the people searched for must still work at."""

    model_config = ConfigDict(extra="forbid")

    name: ShortText
    domain: ShortText


class PeopleSearchBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    who: ShortText
    why: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""
    where: list[ShortText] = Field(default_factory=list, max_length=5)
    leave_out: list[ShortText] = Field(default_factory=list, max_length=20)
    skip_names: list[ShortText] = Field(default_factory=list, max_length=100)
    skip_domains: list[ShortText] = Field(default_factory=list, max_length=50)
    round: int = Field(default=0, ge=0, le=2)
    plan: SearchPlan | None = None
    # Set: each person found is looked up once more, and dropped when they left it.
    employer: Employer | None = None

    @model_validator(mode="after")
    def _check(self) -> PeopleSearchBrief:
        if _EMAIL.search(self.model_dump_json()):
            raise ValueError("the request must not contain an email address")
        if self.round > 0 and self.plan is None:
            raise ValueError("a wider round needs the plan of round 0")
        return self


class PeopleSearchRequest(PeopleSearchBrief):
    # inroad-api's "run_id:round": the same id always names the same search.
    request_id: str = Field(..., min_length=1, max_length=255)


class PersonSource(BaseModel):
    url: str
    kind: SourceKind
    # Words of the page that contain the person's name.
    quote: str
    # When we read the page. Search results carry no date.
    seen_at: datetime | None = None


class PersonLinks(BaseModel):
    website: str | None = None
    linkedin: str | None = None
    github: str | None = None
    # A public contact page of the organization that named them, or of their own site.
    contact: str | None = None


class OpenToTalk(BaseModel):
    """A page's own sentence saying the person is happy to be contacted."""

    quote: str
    url: str


class FoundPerson(BaseModel):
    name: str
    title: str | None = None
    org: str | None = None
    org_domain: str | None = None
    place: str | None = None
    # Only an address the person published themselves (a public GitHub email).
    email: str | None = None
    # More about the person than the quote holds: a GitHub bio and repositories.
    context: str | None = None
    # None means not known, never "no".
    open_to_talk: OpenToTalk | None = None
    # Only for a search with an employer: whether a page shows them there now.
    at_employer: Literal["current", "unclear"] | None = None
    links: PersonLinks = Field(default_factory=PersonLinks)
    sources: list[PersonSource] = Field(default_factory=list)
    found_by: list[str] = Field(default_factory=list)


class FoundCompany(BaseModel):
    """A company whose own team page may list more people. inroad-api reads it
    through /v1/company-people."""

    domain: str
    name: str
    source_url: str
    why: str
    # Its team page was read here, with Olostep and the page model, so
    # inroad-api need not read it again.
    team_page_read: bool = False


class PeopleSearchResult(BaseModel):
    id: UUID
    request_id: str
    status: ResearchRunStatus
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: ResearchRunError | None = None
    plan: SearchPlan | None = None
    companies: list[FoundCompany] = Field(default_factory=list)
    people: list[FoundPerson] = Field(default_factory=list)
    # While the search runs: who it has found so far, before the final checks.
    partial_people: list[FoundPerson] = Field(default_factory=list)
    removed: dict[str, int] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    usage: dict[str, Any] | None = None
    # The "who" was too vague to search: nothing was spent.
    needs_detail: bool = False
    timings: list[dict[str, Any]] = Field(default_factory=list)
    progress: list[dict[str, Any]] = Field(default_factory=list)
