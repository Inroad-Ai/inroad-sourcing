"""GET /v1/company-research/{id}/results: a completed run's facts with their
evidence and source pages, for the run's owner only."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.db import research_run as research_run_db
from app.domain.research_outcomes import CLAIM_TTL, MAX_ATTEMPTS
from app.models.evidence_excerpt import EvidenceExcerpt
from app.models.source_document import SourceDocument
from app.models.structured_fact import StructuredFact
from tests.test_research_ownership import API, INTEL, as_, client, code, create, pool  # noqa: F401

pytestmark = pytest.mark.asyncio


def _document(run_id: uuid.UUID, url: str, page_type: str, text: str) -> SourceDocument:
    return SourceDocument(
        id=uuid.uuid4(),
        research_run_id=run_id,
        normalized_url=url,
        final_url=url,
        page_type=page_type,
        depth=0,
        http_status=200,
        content_type="text/html",
        fetched_at=datetime.now(UTC),
        raw_size_bytes=len(text),
        raw_content_hash="r",
        clean_content_hash="c",
        clean_text=text,
        clean_text_length=len(text),
        original_clean_text_length=len(text),
        truncated=False,
        duplicate_of_urls=[],
        title=f"{page_type} page",
    )


async def _completed_run_with_facts(c, db_session, request_id: str) -> tuple[str, dict]:
    run_id = (await create(c, API, request_id)).json()["id"]
    run_uuid = uuid.UUID(run_id)
    claim = await research_run_db.claim_run(
        db_session, run_id=run_uuid, ttl=CLAIM_TTL, max_attempts=MAX_ATTEMPTS
    )
    about = _document(run_uuid, "https://stripe.com/about", "about", "Stripe builds payments.")
    home = _document(run_uuid, "https://stripe.com", "home", "Financial infrastructure.")
    home.metadata_ = {"acquired_via": "olostep", "olostep_operation": "scrape"}
    fact = StructuredFact(
        id=uuid.uuid4(),
        research_run_id=run_uuid,
        fact_type="company_description",
        value={"text": "Stripe builds payments."},
        identity_key="company_description",
        extractor="company_profile",
        extractor_version="1",
        provider="gemini",
        model="test-model",
    )
    db_session.add_all([about, home, fact])
    await db_session.flush()
    db_session.add(
        EvidenceExcerpt(
            id=uuid.uuid4(),
            fact_id=fact.id,
            source_document_id=about.id,
            excerpt="Stripe builds payments.",
            chunk_index=0,
            start_offset=0,
            end_offset=23,
        )
    )
    await db_session.flush()
    await research_run_db.complete_run(
        db_session,
        claim=claim,
        discovery_result=None,
        crawl_summary=None,
        extraction_summary=None,
        jobs_summary=None,
    )
    return run_id, {"about": str(about.id), "home": str(home.id), "fact": str(fact.id)}


async def test_the_owner_gets_facts_with_evidence_and_sources(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id, ids = await _completed_run_with_facts(c, db_session, "results-1")
        response = await c.get(f"/v1/company-research/{run_id}/results", headers=as_(API))

    assert response.status_code == 200
    body = response.json()
    assert (body["run_id"], body["domain"], body["status"]) == (run_id, "stripe.com", "completed")
    assert [doc["url"] for doc in body["documents"]] == [
        "https://stripe.com",
        "https://stripe.com/about",
    ]
    assert "clean_text" not in body["documents"][0]  # page text never leaves sourcing
    # Provenance: the rendered homepage says so; a crawled page defaults to the crawler.
    assert [doc["acquired_via"] for doc in body["documents"]] == ["olostep", "crawler"]
    [fact] = body["facts"]
    assert (fact["id"], fact["fact_type"], fact["provider"]) == (
        ids["fact"],
        "company_description",
        "gemini",
    )
    [evidence] = fact["evidence"]
    assert evidence == {
        "source_document_id": ids["about"],
        "source_url": "https://stripe.com/about",
        "excerpt": "Stripe builds payments.",
        "start_offset": 0,
        "end_offset": 23,
    }


async def test_another_callers_results_read_as_404(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id, _ = await _completed_run_with_facts(c, db_session, "results-2")
        response = await c.get(f"/v1/company-research/{run_id}/results", headers=as_(INTEL))

    assert (response.status_code, code(response)) == (404, "research_run_not_found")


async def test_results_wait_for_completion(pool):  # noqa: F811
    async with client() as c:
        run_id = (await create(c, API, "results-3")).json()["id"]
        response = await c.get(f"/v1/company-research/{run_id}/results", headers=as_(API))

    assert (response.status_code, code(response)) == (409, "research_results_not_ready")


async def test_results_need_the_read_scope(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id, _ = await _completed_run_with_facts(c, db_session, "results-4")
        wrong_scope = await c.get(
            f"/v1/company-research/{run_id}/results", headers=as_(API, "research:collect")
        )
        anonymous = await c.get(f"/v1/company-research/{run_id}/results")

    assert wrong_scope.status_code == 403
    assert anonymous.status_code == 401


async def test_a_completed_run_without_facts_returns_empty_lists(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id = (await create(c, API, "results-5")).json()["id"]
        claim = await research_run_db.claim_run(
            db_session, run_id=uuid.UUID(run_id), ttl=CLAIM_TTL, max_attempts=MAX_ATTEMPTS
        )
        await research_run_db.complete_run(
            db_session,
            claim=claim,
            discovery_result=None,
            crawl_summary=None,
            extraction_summary=None,
            jobs_summary=None,
        )
        response = await c.get(f"/v1/company-research/{run_id}/results", headers=as_(API))

    assert response.status_code == 200
    assert (response.json()["facts"], response.json()["documents"]) == ([], [])
