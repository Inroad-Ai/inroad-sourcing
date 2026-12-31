"""Request/response shapes for /v1/customer-searches. The request is a
product brief: what the founder sells and who it is for. It names no
person: inroad-api never sends a user id, and an email address anywhere in
the brief is refused."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.research_run import ResearchRunError, ResearchRunStatus

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
CustomerKind = Literal["company", "place", "community", "person"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BriefProduct(_Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    website: str | None = Field(default=None, max_length=500)
    one_liner: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
    ]
    description: LongText
    category: ShortText
    features: list[ShortText] = Field(default_factory=list, max_length=30)
    works_with: list[ShortText] = Field(default_factory=list, max_length=30)
    price: ShortText | None = None
    kind: Literal["software", "physical", "service"]


class BriefCustomerType(_Strict):
    id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")]
    kind: CustomerKind
    name: ShortText
    description: LongText
    signals: list[ShortText] = Field(min_length=1, max_length=10)
    buyer_titles: list[ShortText] = Field(default_factory=list, max_length=10)


class BriefWhere(_Strict):
    scope: Literal["worldwide", "countries", "cities"]
    countries: list[Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]] = Field(
        default_factory=list, max_length=30
    )
    cities: list[ShortText] = Field(default_factory=list, max_length=20)


class BriefExclude(_Strict):
    companies: list[ShortText] = Field(default_factory=list, max_length=100)
    kinds: list[Literal["giants", "chains", "agencies", "competitors", "government"]] = Field(
        default_factory=list
    )


class BriefAlreadyFound(_Strict):
    """Customers the founder already has from earlier searches, so a new
    search spends its places on new ones. Websites are companies' own sites;
    names cover every kind, also places and communities."""

    websites: list[ShortText] = Field(default_factory=list, max_length=500)
    names: list[ShortText] = Field(default_factory=list, max_length=500)


class CustomerSearchBrief(_Strict):
    product: BriefProduct
    customer_types: list[BriefCustomerType] = Field(min_length=1, max_length=6)
    where: BriefWhere
    exclude: BriefExclude = Field(default_factory=BriefExclude)
    already_found: BriefAlreadyFound = Field(default_factory=BriefAlreadyFound)

    @model_validator(mode="after")
    def _no_email(self) -> CustomerSearchBrief:
        if _EMAIL.search(self.model_dump_json()):
            raise ValueError("the brief must not contain an email address")
        return self


class CustomerSearchRequest(CustomerSearchBrief):
    # inroad-api's run id: the same id always names the same search.
    request_id: str = Field(..., min_length=1, max_length=255)


class Proof(BaseModel):
    """An exact sentence and the page it was read on."""

    quote: str
    url: str
    date: str | None = None


class FoundCompetitor(BaseModel):
    """A product like the founder's, named by a web search result. Not
    researched: the website is the result's, the line comes from its title
    and snippet."""

    name: str
    website: str
    about: str


class InvestorBacking(BaseModel):
    """One competitor an investor backs, and where that was read: a funding
    news result (with the exact words that name the investor) or the
    investor's own portfolio page."""

    competitor: str
    round: str | None = None
    source: Literal["news", "portfolio"]
    url: str
    quote: str | None = None


class FoundInvestor(BaseModel):
    """An investor that backs one or more of the founder's competitors."""

    name: str
    # angel: one person investing their own money; firm: a fund or company.
    kind: Literal["firm", "angel"] = "firm"
    backs: list[InvestorBacking]


class ContactPerson(BaseModel):
    name: str
    title: str | None = None
    source_url: str
    own_site: bool


class ContactRoute(BaseModel):
    # No email and no person here: inroad-api adds both. "phone" means the
    # customer's listed number is the best way.
    route: Literal["email", "contact_form", "join_link", "profile", "phone", "none"] = "none"
    person: ContactPerson | None = None
    link: str | None = None
    # The person the search chose to write to, as the people tables know them;
    # never a name or an email. inroad-api reads the name from those tables.
    buyer_id: UUID | None = None
    # A person or a shared inbox was found on the company's own site.
    people_found: bool = False


class FoundWith(BaseModel):
    """One source and the exact query or word that found a customer."""

    source: str
    query: str


class FoundFunding(BaseModel):
    """The newest funding round a report names. The stage and the amount come
    only from the report's own words, so either may be missing."""

    stage: str | None = None
    amount_usd: int | None = None
    reported_on: date
    url: str | None = None


class FoundCustomer(BaseModel):
    kind: CustomerKind
    name: str
    url: str | None = None
    customer_type: str
    why: str
    rank: int
    proof: list[Proof]
    # The sources that found it: job_posts, hn_posts, company_discovery,
    # web_search, competitor_customers, github, yc, betalist, overture.
    found_by: list[str] = Field(default_factory=list)
    # Which query found it, for each source (at most policy.max_found_with).
    found_with: list[FoundWith] = Field(default_factory=list)
    # A place's listed address and business phone.
    address: str | None = None
    phone: str | None = None
    contact: ContactRoute = Field(default_factory=ContactRoute)
    # How many people work there, as the deciding model estimates it, not read
    # from a page. 0 when unknown.
    staff: int = 0
    funding: FoundFunding | None = None
    # What a startup directory (YC, BetaList) files it under.
    tags: list[str] = Field(default_factory=list)
    # Only in the list of a running search: found by a search, not yet
    # researched or decided (core/early.py). Never true in a stored result.
    checking: bool = False


class CustomerSearchResult(BaseModel):
    id: UUID
    request_id: str
    status: ResearchRunStatus
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: ResearchRunError | None = None
    competitors: list[FoundCompetitor] = Field(default_factory=list)
    investors: list[FoundInvestor] = Field(default_factory=list)
    customers: list[FoundCustomer] = Field(default_factory=list)
    # How many candidates were seen, and why the rest were dropped, by reason.
    candidates_seen: int = 0
    removed: dict[str, int] = Field(default_factory=dict)
    usage: dict[str, Any] | None = None
    notes: list[str] = Field(default_factory=list)
    timings: list[dict[str, Any]] = Field(default_factory=list)
    # What the search is doing or did, stage by stage (core/progress.py), while
    # Redis still holds it.
    progress: list[dict[str, Any]] = Field(default_factory=list)
