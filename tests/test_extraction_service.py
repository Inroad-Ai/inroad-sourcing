"""app/services/extraction.py: CompanyExtractionService end-to-end with a
fake provider - no real documents, no real database, no real LLM call.
Covers: concurrency bound respected, task-creation bound respected,
zero-document/zero-task completion, partial extractor failure, full
success producing verified facts with evidence, and deadline handling."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest

from app.domain.extraction import (
    ExtractionPolicy,
    ExtractionWarningCode,
    FactType,
)
from app.domain.llm import LLMInvalidResponseError
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import PageType
from app.extraction.schemas import (
    CompanyProfileExtraction,
    CompanyProfileFact,
    EvidenceQuote,
)
from app.services.extraction import CompanyExtractionService
from tests.fake_llm_provider import FakeStructuredLLMProvider

pytestmark = pytest.mark.asyncio


def _doc(
    url: str, *, page_type: PageType, clean_text: str = "x" * 1000, depth: int = 0
) -> CleanDocument:
    return CleanDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        canonical_url=None,
        page_type=page_type,
        depth=depth,
        http_status=200,
        content_type="text/html",
        fetched_at=datetime.now(UTC),
        raw_size_bytes=len(clean_text),
        etag=None,
        last_modified=None,
        raw_content_hash="h",
        clean_content_hash="c",
        clean_text=clean_text,
        clean_text_length=len(clean_text),
        original_clean_text_length=len(clean_text),
        truncated=False,
        title=None,
        description=None,
        language=None,
        parent_url=None,
    )


async def test_zero_documents_produces_completed_zero_facts():
    service = CompanyExtractionService(
        provider=FakeStructuredLLMProvider(), research_run_id=uuid.uuid4()
    )
    result = await service.extract([])
    assert result.facts == []
    assert result.stats.tasks_created == 0
    assert result.warnings == []


async def test_zero_eligible_documents_produces_completed_zero_facts():
    doc = _doc("https://a.com/blog", page_type=PageType.BLOG)  # unroutable page type
    service = CompanyExtractionService(
        provider=FakeStructuredLLMProvider(), research_run_id=uuid.uuid4()
    )
    result = await service.extract([doc])
    assert result.facts == []
    assert result.stats.tasks_created == 0


async def test_successful_extraction_produces_verified_fact_with_evidence():
    text = (
        "Acme builds payment infrastructure for online businesses. "
        + "Our mission is to grow the GDP of the internet. " * 5
    )
    doc = _doc("https://acme.com/about", page_type=PageType.ABOUT, clean_text=text)

    company_profile = CompanyProfileExtraction(
        facts=[
            CompanyProfileFact(
                fact_type="company_description",
                text="Acme builds payment infrastructure for online businesses.",
                evidence=[EvidenceQuote(quote="Acme builds payment infrastructure")],
            )
        ]
    )
    provider = FakeStructuredLLMProvider(responses={"CompanyProfileExtraction": company_profile})
    service = CompanyExtractionService(provider=provider, research_run_id=uuid.uuid4())

    result = await service.extract([doc])

    assert len(result.facts) == 1
    fact = result.facts[0]
    assert fact.fact_type is FactType.COMPANY_DESCRIPTION
    assert fact.value["text"] == "Acme builds payment infrastructure for online businesses."
    assert len(fact.evidence) == 1
    assert fact.evidence[0].excerpt == "Acme builds payment infrastructure"
    assert result.stats.facts_accepted == 1
    assert result.stats.evidence_verified == 1


async def test_candidate_with_invented_evidence_is_rejected_as_unsupported():
    text = (
        "Acme builds payment infrastructure for online businesses. "
        + "Our mission is to grow the GDP of the internet. " * 5
    )
    doc = _doc("https://acme.com/about", page_type=PageType.ABOUT, clean_text=text)

    company_profile = CompanyProfileExtraction(
        facts=[
            CompanyProfileFact(
                fact_type="company_description",
                text="Acme uses quantum computing.",
                evidence=[EvidenceQuote(quote="a quote that never appears in the source")],
            )
        ]
    )
    provider = FakeStructuredLLMProvider(responses={"CompanyProfileExtraction": company_profile})
    service = CompanyExtractionService(provider=provider, research_run_id=uuid.uuid4())

    result = await service.extract([doc])

    assert result.facts == []
    assert result.stats.facts_rejected == 1
    assert any(w.code == ExtractionWarningCode.UNSUPPORTED_FACT for w in result.warnings)


async def test_partial_extractor_failure_does_not_fail_whole_extraction():
    about_doc = _doc("https://a.com/about", page_type=PageType.ABOUT)
    careers_doc = _doc("https://a.com/careers", page_type=PageType.CAREERS)

    def handler(system_prompt, source_data, schema):
        if schema.__name__ == "CompanyProfileExtraction":
            raise LLMInvalidResponseError("provider exploded")
        return schema()

    provider = FakeStructuredLLMProvider(handler=handler)
    service = CompanyExtractionService(provider=provider, research_run_id=uuid.uuid4())

    result = await service.extract([about_doc, careers_doc])

    assert result.stats.llm_failures == 1
    assert result.stats.llm_tasks_succeeded == 1  # the careers/HIRING task still succeeded
    # Both tasks reached the provider: the failed reply was a request too.
    assert result.stats.llm_calls == 2
    assert any(w.code == ExtractionWarningCode.PROVIDER_FAILURE for w in result.warnings)


async def test_concurrency_never_exceeds_policy_max_concurrent_llm_calls():
    docs = [
        _doc(f"https://a.com/about{i}", page_type=PageType.ABOUT, clean_text="x" * 1000)
        for i in range(10)
    ]
    policy = ExtractionPolicy(
        max_documents=10,
        max_total_chunks=10,
        per_extractor_task_limit=10,
        max_total_tasks=10,
        max_concurrent_llm_calls=2,
    )

    in_flight = 0
    max_in_flight = 0
    lock = asyncio.Lock()

    async def generate_structured(*, system_prompt, source_data, schema):
        nonlocal in_flight, max_in_flight
        async with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.01)
        async with lock:
            in_flight -= 1
        from app.domain.llm import LLMStructuredResult

        return LLMStructuredResult(
            value=schema(),
            provider="fake",
            model="fake",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1,
        )

    class _TrackingProvider:
        async def generate_structured(self, **kwargs):
            return await generate_structured(**kwargs)

    service = CompanyExtractionService(
        provider=_TrackingProvider(), research_run_id=uuid.uuid4(), policy=policy
    )
    await service.extract(docs)

    assert max_in_flight <= 2


async def test_task_budget_bounds_llm_calls_regardless_of_document_count():
    docs = [
        _doc(f"https://a.com/about{i}", page_type=PageType.ABOUT, clean_text="x" * 1000)
        for i in range(50)
    ]
    policy = ExtractionPolicy(
        max_documents=50, max_total_chunks=50, per_extractor_task_limit=50, max_total_tasks=5
    )
    provider = FakeStructuredLLMProvider()
    service = CompanyExtractionService(
        provider=provider, research_run_id=uuid.uuid4(), policy=policy
    )

    result = await service.extract(docs)

    assert result.stats.tasks_created <= 5
    assert result.stats.llm_calls <= 5


async def test_deadline_exceeded_produces_warning_not_failure():
    doc = _doc("https://a.com/about", page_type=PageType.ABOUT)

    async def slow_generate(*, system_prompt, source_data, schema):
        await asyncio.sleep(10)

    class _SlowProvider:
        async def generate_structured(self, **kwargs):
            return await slow_generate(**kwargs)

    policy = ExtractionPolicy(overall_extraction_deadline_seconds=0.05)
    service = CompanyExtractionService(
        provider=_SlowProvider(), research_run_id=uuid.uuid4(), policy=policy
    )

    result = await service.extract([doc])

    deadline = [w for w in result.warnings if w.code == ExtractionWarningCode.DEADLINE_EXCEEDED]
    assert deadline
    # Each names an extractor that did not finish, so the dossier can mark it.
    assert all(w.extractor is not None for w in deadline)
    assert result.facts == []


async def test_document_ids_assigned_deterministically_and_consistently():
    run_id = uuid.uuid4()
    doc = _doc("https://a.com/about", page_type=PageType.ABOUT)
    service = CompanyExtractionService(provider=FakeStructuredLLMProvider(), research_run_id=run_id)

    result_a = await service.extract([doc])
    result_b = await service.extract([doc])

    assert result_a.document_ids == result_b.document_ids
    assert doc.normalized_url in result_a.document_ids


async def test_replies_that_finished_before_the_deadline_are_kept():
    fast_doc = _doc(
        "https://a.com/about", page_type=PageType.ABOUT, clean_text="Acme builds rockets. " * 40
    )
    slow_doc = _doc("https://a.com/careers", page_type=PageType.CAREERS)
    profile = CompanyProfileExtraction(
        facts=[
            CompanyProfileFact(
                fact_type="company_description",
                text="Acme builds rockets.",
                evidence=[EvidenceQuote(quote="Acme builds rockets.")],
            )
        ]
    )

    fast = FakeStructuredLLMProvider(responses={"CompanyProfileExtraction": profile})

    class _HalfSlowProvider:
        async def generate_structured(self, *, system_prompt, source_data, schema):
            if schema.__name__ != "CompanyProfileExtraction":
                await asyncio.sleep(10)
            return await fast.generate_structured(
                system_prompt=system_prompt, source_data=source_data, schema=schema
            )

    policy = ExtractionPolicy(overall_extraction_deadline_seconds=0.2)
    service = CompanyExtractionService(
        provider=_HalfSlowProvider(), research_run_id=uuid.uuid4(), policy=policy
    )

    result = await service.extract([fast_doc, slow_doc])

    assert any(w.code == ExtractionWarningCode.DEADLINE_EXCEEDED for w in result.warnings)
    assert [fact.value["text"] for fact in result.facts] == ["Acme builds rockets."]
    assert result.stats.llm_calls == 1
