"""Typed Pydantic schemas for each extractor's structured LLM output.
These are the schema classes passed to StructuredLLMProvider.generate_
structured - the model's response is validated against these before
anything downstream ever sees it. Keep provider-specific response types
out of this module entirely (see app/domain/llm.py)."""

from __future__ import annotations

from pydantic import BaseModel, Field

# Mirrors ExtractionPolicy.max_evidence_excerpt_chars - a schema-level bound
# so an oversized/invented quote is rejected by Pydantic validation itself,
# before it ever reaches app/domain/evidence.py's presence check.
_MAX_EVIDENCE_CHARS = 500
_MAX_FIELD_CHARS = 500


class EvidenceQuote(BaseModel):
    quote: str = Field(max_length=_MAX_EVIDENCE_CHARS)


class CompanyProfileFact(BaseModel):
    fact_type: str = Field(max_length=64)
    text: str = Field(max_length=_MAX_FIELD_CHARS)
    evidence: list[EvidenceQuote] = Field(default_factory=list, max_length=10)


class CompanyProfileExtraction(BaseModel):
    facts: list[CompanyProfileFact] = Field(default_factory=list, max_length=30)


class ProductCandidate(BaseModel):
    name: str = Field(max_length=_MAX_FIELD_CHARS)
    description: str | None = Field(default=None, max_length=_MAX_FIELD_CHARS)
    category: str | None = Field(default=None, max_length=_MAX_FIELD_CHARS)
    url: str | None = Field(default=None, max_length=_MAX_FIELD_CHARS)
    target_customer: str | None = Field(default=None, max_length=_MAX_FIELD_CHARS)
    evidence: list[EvidenceQuote] = Field(default_factory=list, max_length=10)


class ProductExtraction(BaseModel):
    products: list[ProductCandidate] = Field(default_factory=list, max_length=20)


class EngineeringFact(BaseModel):
    fact_type: str = Field(max_length=64)
    text: str = Field(max_length=_MAX_FIELD_CHARS)
    evidence: list[EvidenceQuote] = Field(default_factory=list, max_length=10)


class EngineeringExtraction(BaseModel):
    facts: list[EngineeringFact] = Field(default_factory=list, max_length=30)


class HiringFact(BaseModel):
    fact_type: str = Field(max_length=64)
    text: str = Field(max_length=_MAX_FIELD_CHARS)
    evidence: list[EvidenceQuote] = Field(default_factory=list, max_length=10)


class HiringExtraction(BaseModel):
    facts: list[HiringFact] = Field(default_factory=list, max_length=30)


class LeaderCandidate(BaseModel):
    name: str = Field(max_length=_MAX_FIELD_CHARS)
    title: str | None = Field(default=None, max_length=_MAX_FIELD_CHARS)
    evidence: list[EvidenceQuote] = Field(default_factory=list, max_length=10)


class LeadershipExtraction(BaseModel):
    leaders: list[LeaderCandidate] = Field(default_factory=list, max_length=30)


class HiringCompanyCandidate(BaseModel):
    """One employer a search result says is hiring (company discovery)."""

    company_name: str = Field(max_length=120)
    role_title: str = Field(max_length=200)
    location: str | None = Field(default=None, max_length=200)
    source_url: str = Field(max_length=2048)
    evidence: list[EvidenceQuote] = Field(default_factory=list, max_length=3)


class OpenWebHiringExtraction(BaseModel):
    companies: list[HiringCompanyCandidate] = Field(default_factory=list, max_length=15)


class CareersPostingCandidate(BaseModel):
    """One opening a company's own careers page lists."""

    title: str = Field(max_length=200)
    location: str | None = Field(default=None, max_length=200)
    evidence: list[EvidenceQuote] = Field(default_factory=list, max_length=3)


class CareersPageExtraction(BaseModel):
    postings: list[CareersPostingCandidate] = Field(default_factory=list, max_length=30)
