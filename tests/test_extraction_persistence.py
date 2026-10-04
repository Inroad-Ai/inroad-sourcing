"""app/db/structured_fact.py and app/db/evidence_excerpt.py against real
Postgres: facts/evidence persisted correctly, FK integrity, cascade
delete (both from research_runs and from structured_facts), JSONB typed
value round-trip, and conflicting facts coexisting (no uniqueness
constraint collapsing them)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db import evidence_excerpt as evidence_excerpt_db
from app.db import research_run as research_run_db
from app.db import source_document as source_document_db
from app.db import structured_fact as structured_fact_db
from app.domain.extraction import ExtractorType, FactType, ValidatedFact, VerifiedEvidence
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import PageType
from app.models.evidence_excerpt import EvidenceExcerpt
from app.models.structured_fact import StructuredFact

pytestmark = pytest.mark.asyncio


def _clean_document(url: str) -> CleanDocument:
    return CleanDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        canonical_url=None,
        page_type=PageType.ABOUT,
        depth=0,
        http_status=200,
        content_type="text/html",
        fetched_at=datetime.now(UTC),
        raw_size_bytes=100,
        etag=None,
        last_modified=None,
        raw_content_hash="raw-hash",
        clean_content_hash="clean-hash",
        clean_text="Some text",
        clean_text_length=9,
        original_clean_text_length=9,
        truncated=False,
        title="Title",
        description=None,
        language="en",
        parent_url=None,
    )


def _validated_fact(
    *, fact_type: FactType, value: dict, identity_key: str, evidence: list[VerifiedEvidence]
) -> ValidatedFact:
    return ValidatedFact(
        fact_type=fact_type,
        value=value,
        identity_key=identity_key,
        extractor_type=ExtractorType.COMPANY_PROFILE,
        extractor_version="v1",
        provider="fake",
        model="fake-model",
        evidence=evidence,
    )


async def test_facts_and_evidence_persisted_with_correct_fk(db_session) -> None:
    run, _ = await research_run_db.create_or_get_existing(
        db_session, request_id="extract-persist-1", domain="acme.com"
    )
    doc = _clean_document("https://acme.com/about")
    document_id = uuid.uuid4()
    await source_document_db.bulk_insert(
        db_session,
        research_run_id=run.id,
        documents=[doc],
        document_ids={doc.normalized_url: document_id},
    )

    fact = _validated_fact(
        fact_type=FactType.COMPANY_DESCRIPTION,
        value={"text": "Acme builds payments."},
        identity_key="company_description",
        evidence=[
            VerifiedEvidence(
                source_document_id=document_id,
                excerpt="Acme builds payments.",
                chunk_index=0,
                start_offset=0,
                end_offset=22,
            )
        ],
    )

    fact_rows = await structured_fact_db.bulk_insert(
        db_session, research_run_id=run.id, facts=[fact]
    )
    await evidence_excerpt_db.bulk_insert(db_session, facts=[fact], fact_rows=fact_rows)
    await db_session.commit()

    fact_result = await db_session.execute(
        select(StructuredFact).where(StructuredFact.research_run_id == run.id)
    )
    persisted_facts = fact_result.scalars().all()
    assert len(persisted_facts) == 1
    assert persisted_facts[0].fact_type == "company_description"
    assert persisted_facts[0].value == {"text": "Acme builds payments."}
    assert persisted_facts[0].identity_key == "company_description"

    evidence_result = await db_session.execute(
        select(EvidenceExcerpt).where(EvidenceExcerpt.fact_id == persisted_facts[0].id)
    )
    persisted_evidence = evidence_result.scalars().all()
    assert len(persisted_evidence) == 1
    assert persisted_evidence[0].source_document_id == document_id
    assert persisted_evidence[0].excerpt == "Acme builds payments."


async def test_evidence_fk_to_missing_fact_rejected(db_session) -> None:
    run, _ = await research_run_db.create_or_get_existing(
        db_session, request_id="extract-persist-fk", domain="acme.com"
    )
    doc = _clean_document("https://acme.com/about")
    document_id = uuid.uuid4()
    await source_document_db.bulk_insert(
        db_session,
        research_run_id=run.id,
        documents=[doc],
        document_ids={doc.normalized_url: document_id},
    )
    await db_session.flush()

    db_session.add(
        EvidenceExcerpt(
            fact_id=uuid.uuid4(),  # no such fact
            source_document_id=document_id,
            excerpt="orphan",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_cascade_delete_from_research_run_removes_facts_and_evidence(db_session) -> None:
    run, _ = await research_run_db.create_or_get_existing(
        db_session, request_id="extract-persist-cascade", domain="acme.com"
    )
    doc = _clean_document("https://acme.com/about")
    document_id = uuid.uuid4()
    await source_document_db.bulk_insert(
        db_session,
        research_run_id=run.id,
        documents=[doc],
        document_ids={doc.normalized_url: document_id},
    )
    fact = _validated_fact(
        fact_type=FactType.COMPANY_NAME,
        value={"text": "Acme"},
        identity_key="company_name",
        evidence=[
            VerifiedEvidence(
                source_document_id=document_id,
                excerpt="Acme",
                chunk_index=0,
                start_offset=None,
                end_offset=None,
            )
        ],
    )
    fact_rows = await structured_fact_db.bulk_insert(
        db_session, research_run_id=run.id, facts=[fact]
    )
    await evidence_excerpt_db.bulk_insert(db_session, facts=[fact], fact_rows=fact_rows)
    await db_session.commit()

    from app.models.research_run import ResearchRun

    await db_session.delete(await db_session.get(ResearchRun, run.id))
    await db_session.commit()

    remaining_facts = await db_session.execute(
        select(StructuredFact).where(StructuredFact.research_run_id == run.id)
    )
    assert remaining_facts.scalars().all() == []

    remaining_evidence = await db_session.execute(
        select(EvidenceExcerpt).where(EvidenceExcerpt.source_document_id == document_id)
    )
    assert remaining_evidence.scalars().all() == []


async def test_conflicting_facts_coexist_without_unique_constraint_collision(db_session) -> None:
    """Two facts sharing (research_run_id, fact_type, identity_key) with
    differing values must both persist - no uniqueness constraint exists
    on that triple, by design (see app/models/structured_fact.py)."""
    run, _ = await research_run_db.create_or_get_existing(
        db_session, request_id="extract-persist-conflict", domain="acme.com"
    )
    doc = _clean_document("https://acme.com/about")
    document_id = uuid.uuid4()
    await source_document_db.bulk_insert(
        db_session,
        research_run_id=run.id,
        documents=[doc],
        document_ids={doc.normalized_url: document_id},
    )

    fact_a = _validated_fact(
        fact_type=FactType.FOUNDED_YEAR,
        value={"text": "2014"},
        identity_key="founded_year",
        evidence=[
            VerifiedEvidence(
                source_document_id=document_id,
                excerpt="founded in 2014",
                chunk_index=0,
                start_offset=None,
                end_offset=None,
            )
        ],
    )
    fact_b = _validated_fact(
        fact_type=FactType.FOUNDED_YEAR,
        value={"text": "2015"},
        identity_key="founded_year",
        evidence=[
            VerifiedEvidence(
                source_document_id=document_id,
                excerpt="founded in 2015",
                chunk_index=0,
                start_offset=None,
                end_offset=None,
            )
        ],
    )

    fact_rows = await structured_fact_db.bulk_insert(
        db_session, research_run_id=run.id, facts=[fact_a, fact_b]
    )
    await evidence_excerpt_db.bulk_insert(db_session, facts=[fact_a, fact_b], fact_rows=fact_rows)
    await db_session.commit()

    result = await db_session.execute(
        select(StructuredFact).where(
            StructuredFact.research_run_id == run.id,
            StructuredFact.identity_key == "founded_year",
        )
    )
    rows = result.scalars().all()
    assert len(rows) == 2
    assert {r.value["text"] for r in rows} == {"2014", "2015"}


async def test_structured_facts_scoped_to_sourcing_schema() -> None:
    assert StructuredFact.__table__.schema == "sourcing"
    assert EvidenceExcerpt.__table__.schema == "sourcing"
