"""Response shape for GET /v1/company-research/{id}/dossier: the structured
research result, schema version 2. `/results` (facts and documents only)
stays as it was for existing clients.

Never in here: page bodies, full job descriptions, private contact data,
prompts, raw model output or credentials. People and company signals are
collected by their own runs and read from /v1/company-people and
/v1/company-signals; the dossier covers what one research run gathered."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.research_run import ResearchRunStatus


class DossierEvidence(BaseModel):
    source_url: str
    excerpt: str


class DossierFact(BaseModel):
    fact_type: str
    value: dict
    # "evidence_verified": every excerpt was found verbatim in the page it
    # cites. A fact without one is never returned.
    verification: str = "evidence_verified"
    extractor: str
    provider: str
    model: str
    evidence: list[DossierEvidence]


class DossierProduct(BaseModel):
    name: str
    description: str | None = None
    category: str | None = None
    url: str | None = None
    target_customer: str | None = None
    evidence: list[DossierEvidence]


class DossierLeader(BaseModel):
    """Named on the company's own site. Public role data only."""

    name: str
    title: str | None = None
    verification: str = "named_on_company_site"
    evidence: list[DossierEvidence]


class DossierJobBoard(BaseModel):
    provider: str
    board_token: str
    discovered_from_url: str | None = None
    last_checked_at: datetime | None = None
    last_complete_scan_at: datetime | None = None


class DossierPostingContact(BaseModel):
    """Someone the posting itself names: who the role reports to, or who to
    contact about it (app/discovery/posting_contacts.py)."""

    relation: str
    name: str | None = None
    title: str | None = None
    email: str | None = None
    excerpt: str


class DossierJobOpening(BaseModel):
    title: str
    url: str
    provider: str
    department: str | None = None
    locations: list[str] = Field(default_factory=list)
    workplace_type: str | None = None
    employment_type: str | None = None
    posted_at: datetime | None = None
    first_seen_at: datetime
    last_seen_at: datetime
    # app/domain/research_dossier.JobAvailability
    availability: str
    country: str | None = None
    description_excerpt: str | None = None
    contacts: list[DossierPostingContact] = Field(default_factory=list)
    # Technologies the posting names (app/discovery/posting_skills.py).
    skills: list[str] = Field(default_factory=list)
    # What the posting's own text says about a visa or relocation help
    # (app/discovery/visa_statement.py): offered, not_offered or not_stated.
    visa_sponsorship: str = "not_stated"
    relocation_support: str = "not_stated"


class DossierHiring(BaseModel):
    statements: list[DossierFact] = Field(default_factory=list)
    careers_pages: list[str] = Field(default_factory=list)
    boards: list[DossierJobBoard] = Field(default_factory=list)
    openings: list[DossierJobOpening] = Field(default_factory=list)
    # Counts over every posting on the boards, not just the returned page.
    open_postings: int = 0
    closed_postings: int = 0
    openings_truncated: bool = False


class DossierDocument(BaseModel):
    url: str
    page_type: str
    title: str | None = None
    fetched_at: datetime
    acquired_via: str = "crawler"


class CategoryCoverage(BaseModel):
    # not_researched | not_found | found_verified | found_uncertain |
    # collection_failed. A statement about this research, never about the
    # company: not_found is "the pages read said nothing", not "none exist".
    status: str
    reason: str
    items: int = 0
    fresh_until: datetime | None = None


class PartialFailure(BaseModel):
    stage: str
    code: str
    message: str


class ProviderUsage(BaseModel):
    provider: str
    operation: str
    requests: int
    retries: int | None = None
    max_requests: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_hits: int | None = None
    # Provider-call detail, set where the provider reports it (Olostep).
    failures: int | None = None
    searches: int | None = None
    scrapes: int | None = None
    refused_count: int | None = None
    # "provider_budget" (every billed request counted) or "task_results".
    source: str | None = None


class CompanyResearchDossier(BaseModel):
    schema_version: int
    run_id: UUID
    domain: str
    status: ResearchRunStatus
    requested_at: datetime
    researched_at: datetime | None = None
    company_name: str | None = None
    homepage_url: str | None = None
    # The homepage's own icon (apple-touch-icon, else favicon), https only.
    logo_url: str | None = None
    overview: list[DossierFact] = Field(default_factory=list)
    products: list[DossierProduct] = Field(default_factory=list)
    leadership: list[DossierLeader] = Field(default_factory=list)
    engineering: list[DossierFact] = Field(default_factory=list)
    hiring: DossierHiring = Field(default_factory=DossierHiring)
    documents: list[DossierDocument] = Field(default_factory=list)
    coverage: dict[str, CategoryCoverage] = Field(default_factory=dict)
    partial_failures: list[PartialFailure] = Field(default_factory=list)
    usage: list[ProviderUsage] = Field(default_factory=list)
