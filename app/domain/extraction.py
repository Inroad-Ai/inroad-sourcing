"""Pure domain types for structured company extraction. No SQLAlchemy, no
httpx, no LLM SDK, no Pydantic validation machinery - same contract as
app/domain/website_crawl.py and app/domain/website_discovery.py.

The LLM is an extractor, not a source of truth. The source of truth is
SourceDocument + Evidence: every persisted fact must trace back to a
verified excerpt of a document this service actually crawled. See
app/services/extraction.py for the orchestration that turns CleanDocuments
into ValidatedFacts, and app/evidence.py for the verification that makes
that traceability real rather than aspirational.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from app.domain.website_discovery import PageType

EXTRACTION_SCHEMA_VERSION = 1

# Namespace for deriving a stable source-document UUID from
# (research_run_id, normalized_url) *before* any row is written - see
# assign_source_document_id. Fixed, arbitrary, never changed once in use:
# changing it would silently reassign every future document a different id
# than a past run with the same (research_run_id, normalized_url) would have
# gotten, which can't happen anyway since research_run_id is unique per run,
# but the constant still has to be stable across process restarts.
SOURCE_DOCUMENT_ID_NAMESPACE = uuid.UUID("3b4d9b1a-6b7f-4b7e-9b1a-6b7f4b7e9b1a")


def assign_source_document_id(research_run_id: uuid.UUID, normalized_url: str) -> uuid.UUID:
    """Deterministic id for a CleanDocument's eventual SourceDocument row,
    computed before that row exists. Extraction needs a source_document_id
    to stamp onto evidence it produces from a CleanDocument that has not
    been persisted yet (see CompanyResearchService.run) - deriving it from
    the same (research_run_id, normalized_url) tuple that source_documents'
    own unique constraint is keyed on means the id computed here is
    guaranteed to match the id the row actually gets at insert time."""
    return uuid.uuid5(SOURCE_DOCUMENT_ID_NAMESPACE, f"{research_run_id}:{normalized_url}")


class ExtractorType(StrEnum):
    COMPANY_PROFILE = "company_profile"
    PRODUCTS = "products"
    ENGINEERING = "engineering"
    HIRING = "hiring"
    LEADERSHIP = "leadership"


# Every extractor's current prompt/behavior version. Bumping one of these
# is a deliberate decision about that extractor's prompt changing, never
# about the persisted schema shape - see EXTRACTION_SCHEMA_VERSION for that.
EXTRACTOR_VERSIONS: dict[ExtractorType, str] = {
    ExtractorType.COMPANY_PROFILE: "v2",
    ExtractorType.PRODUCTS: "v1",
    ExtractorType.ENGINEERING: "v1",
    ExtractorType.HIRING: "v1",
    ExtractorType.LEADERSHIP: "v1",
}

# Deterministic PageType -> ExtractorType routing. A PageType absent from
# this table maps to zero extractors - not "every extractor", not "picked
# by an LLM". JOB/BLOG/NEWS/PRESS/CONTACT/CUSTOMERS/SECURITY/DOCS/OTHER are
# deliberately absent: news/blog stable-fact extraction and anything else
# not explicitly routed here is out of scope for this PR.
PAGE_TYPE_EXTRACTORS: dict[PageType, tuple[ExtractorType, ...]] = {
    PageType.HOME: (ExtractorType.COMPANY_PROFILE,),
    PageType.ABOUT: (ExtractorType.COMPANY_PROFILE,),
    PageType.COMPANY: (ExtractorType.COMPANY_PROFILE,),
    PageType.PRODUCT: (ExtractorType.PRODUCTS,),
    PageType.PRODUCTS: (ExtractorType.PRODUCTS,),
    PageType.ENGINEERING: (ExtractorType.ENGINEERING,),
    PageType.CAREERS: (ExtractorType.HIRING,),
    PageType.JOBS: (ExtractorType.HIRING,),
    PageType.TEAM: (ExtractorType.LEADERSHIP,),
    PageType.LEADERSHIP: (ExtractorType.LEADERSHIP,),
    PageType.PEOPLE: (ExtractorType.LEADERSHIP,),
}


class FactType(StrEnum):
    COMPANY_NAME = "company_name"
    COMPANY_DESCRIPTION = "company_description"
    INDUSTRY = "industry"
    BUSINESS_MODEL = "business_model"
    HEADQUARTERS = "headquarters"
    FOUNDED_YEAR = "founded_year"
    MISSION = "mission"
    COMPANY_VALUE = "company_value"
    COMPANY_SIZE = "company_size"
    PRODUCT = "product"
    TARGET_CUSTOMER = "target_customer"
    TECHNOLOGY = "technology"
    ENGINEERING_PRACTICE = "engineering_practice"
    HIRING_STATUS = "hiring_status"
    HIRING_AREA = "hiring_area"
    WORKPLACE_POLICY = "workplace_policy"
    BENEFIT = "benefit"
    LEADER = "leader"


class FactCardinality(StrEnum):
    """SINGLETON: one true value is expected for this fact type within a
    research run - differing candidate values for the same fact_type are a
    conflict, not independent facts, so identity_key is the fact_type alone
    and every candidate collides into the same identity group regardless of
    value (that collision IS the conflict signal). MULTI_VALUED: many
    values legitimately coexist (a company has several products, several
    technologies) - identity_key includes the (normalized) value itself, so
    distinct values are distinct facts, not conflicting ones."""

    SINGLETON = "singleton"
    MULTI_VALUED = "multi_valued"


FACT_CARDINALITY: dict[FactType, FactCardinality] = {
    FactType.COMPANY_NAME: FactCardinality.SINGLETON,
    FactType.COMPANY_DESCRIPTION: FactCardinality.SINGLETON,
    FactType.HEADQUARTERS: FactCardinality.SINGLETON,
    FactType.FOUNDED_YEAR: FactCardinality.SINGLETON,
    FactType.MISSION: FactCardinality.SINGLETON,
    FactType.COMPANY_SIZE: FactCardinality.SINGLETON,
    FactType.BUSINESS_MODEL: FactCardinality.SINGLETON,
    FactType.HIRING_STATUS: FactCardinality.SINGLETON,
    FactType.WORKPLACE_POLICY: FactCardinality.SINGLETON,
    FactType.INDUSTRY: FactCardinality.MULTI_VALUED,
    FactType.COMPANY_VALUE: FactCardinality.MULTI_VALUED,
    FactType.TARGET_CUSTOMER: FactCardinality.MULTI_VALUED,
    FactType.TECHNOLOGY: FactCardinality.MULTI_VALUED,
    FactType.ENGINEERING_PRACTICE: FactCardinality.MULTI_VALUED,
    FactType.HIRING_AREA: FactCardinality.MULTI_VALUED,
    FactType.BENEFIT: FactCardinality.MULTI_VALUED,
    FactType.PRODUCT: FactCardinality.MULTI_VALUED,
    FactType.LEADER: FactCardinality.MULTI_VALUED,
}


def normalize_identity_text(text: str) -> str:
    """Whitespace-collapsed, lowercased - identity matching only, never
    used for the stored/displayed value itself."""
    return " ".join(text.split()).lower()


def identity_key(fact_type: FactType, *, text: str | None = None, name: str | None = None) -> str:
    """Semantic fact/entity identity for dedup/conflict grouping - not a
    generic string-normalization utility. For a SINGLETON fact_type the key
    is the fact_type alone: every candidate value collides into one
    identity group regardless of what the value says, which is exactly how
    FOUNDED_YEAR=2014 and FOUNDED_YEAR=2015 end up detected as conflicting
    rather than as two unrelated facts. For a MULTI_VALUED scalar fact, the
    key includes the normalized value, since distinct values are distinct,
    coexisting facts (TECHNOLOGY "python" and TECHNOLOGY "go" both stand).
    PRODUCT/LEADER use name as the stable identity field - a product's
    description or a leader's title may genuinely vary across source pages
    without that being a conflict about *which* product/person this is."""
    cardinality = FACT_CARDINALITY[fact_type]
    if cardinality is FactCardinality.SINGLETON:
        return fact_type.value
    if fact_type is FactType.PRODUCT:
        assert name is not None
        return f"product:{normalize_identity_text(name)}"
    if fact_type is FactType.LEADER:
        assert name is not None
        return f"leader:{normalize_identity_text(name)}"
    assert text is not None
    return f"{fact_type.value}:{normalize_identity_text(text)}"


@dataclass(frozen=True)
class ExtractionPolicy:
    """Conservative defaults for one extraction stage. Plain dataclass, not
    pydantic Settings - same precedent as CrawlPolicy/DiscoveryPolicy:
    application policy, not operational config. Provider credentials/model
    name stay in app/core/settings.py, deliberately separate."""

    max_documents: int = 40
    min_document_chars: int = 200
    max_chunks_per_document: int = 6
    max_chars_per_chunk: int = 4_000
    chunk_overlap_chars: int = 200
    max_total_chunks: int = 120
    # Gates ExtractionTask count per extractor type, not raw chunk count -
    # a chunk routed to two extractors produces two tasks.
    per_extractor_task_limit: int = 30
    # The actual hard cost invariant: max LLM calls per research run, across
    # every extractor combined, before any retry multiplies it further.
    max_total_tasks: int = 120
    max_concurrent_llm_calls: int = 4
    # Total provider call attempts including the first - NOT retries after
    # the first. max_attempts=3 means at most 3 calls ever happen for one
    # task, never 4.
    max_attempts: int = 3
    max_evidence_excerpt_chars: int = 500
    overall_extraction_deadline_seconds: float = 180.0


DEFAULT_EXTRACTION_POLICY = ExtractionPolicy()


@dataclass(frozen=True)
class DocumentChunk:
    """A bounded slice of one CleanDocument's clean_text, carrying full
    provenance. Transient - never persisted (see app/domain/chunking.py's
    module docstring for why)."""

    chunk_id: str
    source_document_id: uuid.UUID
    source_url: str
    page_type: PageType
    chunk_index: int
    text: str
    start_offset: int
    end_offset: int


def make_chunk_id(source_document_id: uuid.UUID, chunk_index: int, text: str) -> str:
    """Deterministic, reproducible across runs on identical input - derived
    from identity + position + content, not randomness."""
    digest = hashlib.sha256(f"{source_document_id}:{chunk_index}:{text}".encode()).hexdigest()
    return digest[:16]


@dataclass(frozen=True)
class ExtractionTask:
    task_id: str
    extractor_type: ExtractorType
    extractor_version: str
    chunk: DocumentChunk


def make_task_id(chunk_id: str, extractor_type: ExtractorType) -> str:
    digest = hashlib.sha256(f"{chunk_id}:{extractor_type.value}".encode()).hexdigest()
    return digest[:16]


@dataclass(frozen=True)
class EvidenceReference:
    """Model-claimed, unverified at this point - see app/evidence.py for
    the deterministic presence check that must pass before this can
    support a persisted fact."""

    quote: str


@dataclass(frozen=True)
class CandidateFact:
    """One LLM-extracted claim, prior to evidence verification and
    dedup/conflict resolution."""

    fact_type: FactType
    value: dict
    extractor_type: ExtractorType
    extractor_version: str
    source_document_id: uuid.UUID
    chunk_id: str
    evidence: list[EvidenceReference]


@dataclass(frozen=True)
class VerifiedEvidence:
    """An EvidenceReference that has passed deterministic presence/grounding
    verification against its source chunk - see app/evidence.py. Proves the
    quote exists verbatim (after whitespace/Unicode normalization) in the
    specific chunk the candidate came from. Does NOT prove the quote
    semantically supports the claim it was attached to - see
    app/evidence.py's module docstring for why that distinction matters."""

    source_document_id: uuid.UUID
    excerpt: str
    chunk_index: int | None
    start_offset: int | None
    end_offset: int | None


@dataclass(frozen=True)
class ValidatedFact:
    """A CandidateFact that survived evidence verification, ready for
    dedup/conflict resolution and persistence."""

    fact_type: FactType
    value: dict
    identity_key: str
    extractor_type: ExtractorType
    extractor_version: str
    provider: str
    model: str
    evidence: list[VerifiedEvidence]


class ExtractionWarningCode(StrEnum):
    UNSUPPORTED_FACT = "unsupported_fact"
    CONFLICTING_FACT = "conflicting_fact"
    MALFORMED_OUTPUT = "malformed_output"
    PROVIDER_FAILURE = "provider_failure"
    DEADLINE_EXCEEDED = "deadline_exceeded"


@dataclass(frozen=True)
class ExtractionWarning:
    code: ExtractionWarningCode
    message: str
    fact_type: FactType | None = None
    identity_key: str | None = None
    task_id: str | None = None
    # Which extractor a provider failure belongs to, so a reader can tell
    # "this category's pages could not be read" from "nothing was stated".
    extractor: ExtractorType | None = None


@dataclass
class ExtractionStats:
    documents_considered: int = 0
    documents_selected: int = 0
    chunks_created: int = 0
    tasks_created: int = 0
    llm_calls: int = 0
    llm_retries: int = 0
    llm_failures: int = 0
    facts_candidate: int = 0
    facts_accepted: int = 0
    facts_rejected: int = 0
    facts_deduplicated: int = 0
    conflicts: int = 0
    evidence_candidate: int = 0
    evidence_verified: int = 0
    evidence_rejected: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    # llm_calls counts billable requests (retries included) and the token
    # totals cover every one of them, failed or truncated replies too, when
    # the run's LLMCallBudget is the source ("provider_budget"). Without a
    # budget only finished tasks are known ("task_results").
    llm_tasks_succeeded: int = 0
    # Tasks refused before any request was sent (call budget spent, input
    # over the per-request limit): failures that cost nothing.
    llm_tasks_not_sent: int = 0
    usage_source: str = "task_results"


@dataclass(frozen=True)
class CompanyExtractionResult:
    facts: list[ValidatedFact]
    started_at: datetime
    completed_at: datetime
    stats: ExtractionStats
    warnings: list[ExtractionWarning]
    schema_version: int = EXTRACTION_SCHEMA_VERSION
    # Carried through so the persistence layer can assign/validate
    # source_document_id FKs without re-deriving them.
    document_ids: dict[str, uuid.UUID] = field(default_factory=dict)
