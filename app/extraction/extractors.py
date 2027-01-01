"""Maps each extractor's typed schema response into CandidateFacts. One
function per ExtractorType - deliberately not generic/polymorphic, since
each extractor's output shape genuinely differs (see app/extraction/
schemas.py) and forcing a shared abstraction here would hide that."""

from __future__ import annotations

from pydantic import BaseModel

from app.domain.extraction import (
    CandidateFact,
    EvidenceReference,
    ExtractionTask,
    ExtractorType,
    FactType,
)
from app.domain.page_words import names_a_page, states_money
from app.extraction.schemas import (
    CompanyProfileExtraction,
    EngineeringExtraction,
    HiringExtraction,
    LeadershipExtraction,
    ProductExtraction,
)

# Only fact_type strings a given extractor's prompt actually asked for are
# accepted - an unrecognized fact_type from the model is dropped, not
# coerced into something it didn't mean.
_COMPANY_PROFILE_FACT_TYPES = {
    "company_name": FactType.COMPANY_NAME,
    "company_description": FactType.COMPANY_DESCRIPTION,
    "industry": FactType.INDUSTRY,
    "business_model": FactType.BUSINESS_MODEL,
    "headquarters": FactType.HEADQUARTERS,
    "founded_year": FactType.FOUNDED_YEAR,
    "mission": FactType.MISSION,
    "company_value": FactType.COMPANY_VALUE,
    "company_size": FactType.COMPANY_SIZE,
}

_ENGINEERING_FACT_TYPES = {
    "technology": FactType.TECHNOLOGY,
    "engineering_practice": FactType.ENGINEERING_PRACTICE,
}

_HIRING_FACT_TYPES = {
    "hiring_status": FactType.HIRING_STATUS,
    "hiring_area": FactType.HIRING_AREA,
    "workplace_policy": FactType.WORKPLACE_POLICY,
    "benefit": FactType.BENEFIT,
}


def to_candidate_facts(task: ExtractionTask, output: object) -> list[CandidateFact]:
    if task.extractor_type is ExtractorType.COMPANY_PROFILE:
        assert isinstance(output, CompanyProfileExtraction)
        return _from_scalar_facts(task, output.facts, _COMPANY_PROFILE_FACT_TYPES)
    if task.extractor_type is ExtractorType.PRODUCTS:
        assert isinstance(output, ProductExtraction)
        return _from_products(task, output.products)
    if task.extractor_type is ExtractorType.ENGINEERING:
        assert isinstance(output, EngineeringExtraction)
        return _from_scalar_facts(task, output.facts, _ENGINEERING_FACT_TYPES)
    if task.extractor_type is ExtractorType.HIRING:
        assert isinstance(output, HiringExtraction)
        return _from_scalar_facts(task, output.facts, _HIRING_FACT_TYPES)
    if task.extractor_type is ExtractorType.LEADERSHIP:
        assert isinstance(output, LeadershipExtraction)
        return _from_leaders(task, output.leaders)
    raise AssertionError(f"unhandled extractor type: {task.extractor_type!r}")


def _from_scalar_facts(
    task: ExtractionTask, facts: list, fact_type_map: dict[str, FactType]
) -> list[CandidateFact]:
    candidates: list[CandidateFact] = []
    for fact in facts:
        fact_type = fact_type_map.get(fact.fact_type)
        if fact_type is None:
            continue
        text = fact.text.strip()
        if not text:
            continue
        candidates.append(
            CandidateFact(
                fact_type=fact_type,
                value={"text": text},
                extractor_type=task.extractor_type,
                extractor_version=task.extractor_version,
                source_document_id=task.chunk.source_document_id,
                chunk_id=task.chunk.chunk_id,
                evidence=[EvidenceReference(quote=e.quote) for e in fact.evidence],
            )
        )
    return candidates


def _from_products(task: ExtractionTask, products: list) -> list[CandidateFact]:
    candidates: list[CandidateFact] = []
    for product in products:
        name = product.name.strip()
        if not name:
            continue
        value = {"name": name}
        if product.description:
            value["description"] = product.description.strip()
        if product.category:
            value["category"] = product.category.strip()
        if product.url:
            value["url"] = product.url.strip()
        if product.target_customer:
            value["target_customer"] = product.target_customer.strip()
        candidates.append(
            CandidateFact(
                fact_type=FactType.PRODUCT,
                value=value,
                extractor_type=task.extractor_type,
                extractor_version=task.extractor_version,
                source_document_id=task.chunk.source_document_id,
                chunk_id=task.chunk.chunk_id,
                evidence=[EvidenceReference(quote=e.quote) for e in product.evidence],
            )
        )
    return candidates


def _from_leaders(task: ExtractionTask, leaders: list) -> list[CandidateFact]:
    candidates: list[CandidateFact] = []
    for leader in leaders:
        name = leader.name.strip()
        if not name or names_a_page(name):
            continue
        value = {"name": name}
        if leader.title and not states_money(leader.title):
            value["title"] = leader.title.strip()
        candidates.append(
            CandidateFact(
                fact_type=FactType.LEADER,
                value=value,
                extractor_type=task.extractor_type,
                extractor_version=task.extractor_version,
                source_document_id=task.chunk.source_document_id,
                chunk_id=task.chunk.chunk_id,
                evidence=[EvidenceReference(quote=e.quote) for e in leader.evidence],
            )
        )
    return candidates


# ExtractorType -> its structured-output schema class, used by
# app/services/extraction.py to know which schema to pass to
# generate_structured for a given task.
SCHEMA_FOR_EXTRACTOR: dict[ExtractorType, type[BaseModel]] = {
    ExtractorType.COMPANY_PROFILE: CompanyProfileExtraction,
    ExtractorType.PRODUCTS: ProductExtraction,
    ExtractorType.ENGINEERING: EngineeringExtraction,
    ExtractorType.HIRING: HiringExtraction,
    ExtractorType.LEADERSHIP: LeadershipExtraction,
}
