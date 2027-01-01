"""The package one refresh builds for one industry: everything the Explore
pages show. inroad-api copies it whole (GET /v1/industries/{slug}). Public
data only; every fact carries where it came from and when."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.pipelines.industry_explore.core.progress import IndustryProgress

PACKAGE_SCHEMA_VERSION = 1

EventKind = Literal["funding", "hiring", "launch", "other"]
# How strong the proof is: the company's own page, a press report, or only a
# listing (an investor's portfolio is a sign of funding, not an amount).
ProofStrength = Literal["own_page", "press", "listing", "job_board"]
ProblemKind = Literal["shared", "other", "unknown"]


class SourceRef(BaseModel):
    source: str
    url: str | None = None


class LatestFunding(BaseModel):
    """A company's most recent public funding round. The amount is null when
    the round is known but its size is not."""

    amount_usd: int | None = None
    announced_on: date
    stage: str | None = None
    # True when this is the only round we know of ("First money in July"),
    # false when an earlier one exists ("Raised in May").
    is_first: bool = False


class Company(BaseModel):
    domain: str
    name: str
    sub_industry: str | None = None
    problem: str | None = None
    problem_slug: str | None = None
    approach: str | None = None
    one_line: str | None = None
    quote: str
    quote_url: str | None = None
    # How it charges, in the page's exact words, when the page says it; the
    # URL is the page the words were read from.
    charge: str | None = None
    charge_url: str | None = None
    sources: list[SourceRef] = Field(default_factory=list)
    # Job titles and skills from its open posts (rules, no model): For you
    # and "Where software people fit" are computed from these in inroad-api.
    role_words: list[str] = Field(default_factory=list)
    software_roles_90d: int = 0
    # Its software postings, for the problem's role cards; not published here.
    software_posts: list[SoftwareRole] = Field(default_factory=list, exclude=True)
    funding_rounds_12m: int = 0
    hiring_posts_90d: int = 0
    # The card facts (core/facts.py), read from register leads and the funding
    # index. Each is null when no source carries it, never a guess.
    founded_year: int | None = None
    team_size: int | None = None
    country: str | None = None
    latest_funding: LatestFunding | None = None


class SubIndustryCounts(BaseModel):
    slug: str
    name: str
    companies: int
    funding_rounds_12m: int | None
    hiring_posts_90d: int | None
    # Of these companies, how many we know a start year for (the honest
    # denominator), and how many started this year or last year. Both read
    # from our own data, so they are a real count, never "not known yet".
    known_year: int = 0
    started_recent: int = 0


class Counts(BaseModel):
    companies: int
    # None: not known yet. Never a zero that was not checked.
    funding_rounds_12m: int | None
    hiring_posts_90d: int | None
    by_sub_industry: list[SubIndustryCounts]
    # Across the whole industry: companies with a known start year, and
    # companies that started this year or last year.
    known_year: int = 0
    started_recent: int = 0
    sources_note: str
    read_on: date


class Event(BaseModel):
    key: str  # stable: the same event keeps it, so it is shown once
    kind: EventKind
    title: str
    domain: str
    company_name: str
    happened_on: date
    proof: ProofStrength
    source_url: str | None = None
    source_name: str
    found_on: date


class Person(BaseModel):
    key: str
    name: str
    role: str
    # founder and leader: named on their company's site or YC page;
    # investor: a firm whose own portfolio page lists companies here.
    kind: Literal["founder", "leader", "researcher", "investor"]
    domain: str | None = None
    company_name: str | None = None
    why: str
    source_url: str | None = None
    # Where the name was read: company_site, yc, portfolio.
    source: str = "company_site"
    # For an investor: the companies of this industry it backs.
    backs: list[str] = Field(default_factory=list)


class Community(BaseModel):
    name: str
    url: str
    why_join: str


class Course(BaseModel):
    title: str
    url: str


class SoftwareRole(BaseModel):
    """One software posting from a company's own job board."""

    title: str
    company_name: str
    domain: str
    url: str
    seen_on: date


class Approach(BaseModel):
    slug: str
    name: str
    domains: list[str]
    software_roles_90d: int = 0


class Problem(BaseModel):
    slug: str
    title: str
    summary: str
    kind: ProblemKind
    approaches: list[Approach]
    domains: list[str]
    software_roles_90d: int = 0
    # "Where software people fit": a fixed sentence from hiring posts, no
    # model. None when no company here posted a software role in 90 days.
    software_fit: str | None = None
    # The postings behind that sentence, newest first, at most MAX_ROLE_CARDS.
    software_roles: list[SoftwareRole] = Field(default_factory=list)


class PrimerSentence(BaseModel):
    text: str
    sources: list[int]


class PrimerSection(BaseModel):
    heading: str
    sentences: list[PrimerSentence]


class PrimerSource(BaseModel):
    n: int
    title: str
    url: str | None = None
    on: date | None = None


class Primer(BaseModel):
    status: Literal["ready", "not_ready"]
    audience: Literal["software"] = "software"
    written_on: date | None = None
    sections: list[PrimerSection] = Field(default_factory=list)
    sources: list[PrimerSource] = Field(default_factory=list)
    # Its problems' slugs when written: a change means writing again.
    problem_slugs: list[str] = Field(default_factory=list)
    # "Go deeper": links a person picked for this industry.
    courses: list[Course] = Field(default_factory=list)


class SubIndustry(BaseModel):
    slug: str
    name: str


class IndustryPackage(BaseModel):
    schema_version: int = PACKAGE_SCHEMA_VERSION
    slug: str
    name: str
    blurb: str
    summary: str | None = None
    sub_industries: list[SubIndustry]
    counts: Counts
    companies: list[Company]
    problems: list[Problem]
    problems_shown_first: int
    # Only events found by this refresh: inroad-api adds them to its feed and
    # never deletes the old ones.
    events: list[Event]
    people: list[Person]
    # Hand-picked, with a reason to join; empty hides the tab.
    communities: list[Community] = Field(default_factory=list)
    primer: Primer
    # Parts that failed today; the page says "not known yet" for them.
    missing: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class Totals(BaseModel):
    companies: int
    funding_rounds_12m: int
    problems: int


class IndustryVersion(BaseModel):
    slug: str
    name: str
    version: int
    published_at: datetime
    totals: Totals


class IndustryVersionList(BaseModel):
    industries: list[IndustryVersion]


class IndustryDetail(IndustryVersion):
    package: IndustryPackage


class IndustryRequestIn(BaseModel):
    words: str = Field(min_length=1, max_length=200)
    # A country or region to look in; None means anywhere.
    location: str | None = Field(default=None, max_length=60)
    # False: only find an industry we have; never define a new one.
    allow_new: bool = True


class IndustryRequestOut(BaseModel):
    """existing: we have it (listed, or asked for before). created: defined
    now and its first build started. not_an_industry: the words are not one.
    daily_limit: today's new industries are used up. unavailable: no model.
    not_found: allow_new was false and we have no such industry."""

    status: Literal[
        "existing", "created", "not_an_industry", "daily_limit", "unavailable", "not_found"
    ]
    slug: str | None = None
    name: str | None = None


class PreviewCompany(BaseModel):
    domain: str
    name: str
    one_line: str | None = None
    sub_industry: str | None = None
    # False while its site is read and sorted: it may still be left out.
    checked: bool = False


class PreviewPart(BaseModel):
    slug: str
    name: str
    companies: int


class PreviewProblem(BaseModel):
    slug: str
    title: str
    summary: str
    company_count: int


class IndustryPreview(BaseModel):
    """A few of each kind a first build has found so far (core/preview.py)."""

    companies: list[PreviewCompany] = Field(default_factory=list)
    parts: list[PreviewPart] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    people: list[Person] = Field(default_factory=list)
    problems: list[PreviewProblem] = Field(default_factory=list)
    communities: list[Community] = Field(default_factory=list)


class IndustryStatusOut(BaseModel):
    """building: a refresh is queued or running. published: a version is live.
    collecting: built, but too few companies to go live yet. failed: the last
    build failed. unknown: no such industry."""

    slug: str
    name: str | None
    state: Literal["building", "published", "collecting", "failed", "unknown"]
    version: int | None = None
    companies: int | None = None
    # While building: the step running now and its counts.
    progress: IndustryProgress | None = None
    # While the first version is built: what it has found so far.
    preview: IndustryPreview | None = None
