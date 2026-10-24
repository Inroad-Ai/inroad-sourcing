"""app/db/source_document.py against real Postgres: bulk insert, run
isolation, the unique constraint, cascade delete, the metadata_/metadata
reserved-name workaround, and FIX 6's "no hash indexes" regression guard."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db import research_run as research_run_db
from app.db import source_document as source_document_db
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import PageType

pytestmark = pytest.mark.asyncio


def _clean_document(
    url: str, *, content_hash: str = "hash-a", duplicate_of: list[str] | None = None
) -> CleanDocument:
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
        etag='"abc"',
        last_modified="Mon, 01 Jan 2024 00:00:00 GMT",
        raw_content_hash="raw-" + content_hash,
        clean_content_hash=content_hash,
        clean_text="Some text",
        clean_text_length=9,
        original_clean_text_length=9,
        truncated=False,
        title="Title",
        description="Description",
        language="en",
        parent_url=None,
        duplicate_of_urls=duplicate_of or [],
        metadata={"og_title": "Acme"},
    )


async def test_bulk_insert_persists_expected_rows(db_session) -> None:
    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="persist-1", domain="acme.com"
    )
    documents = [
        _clean_document("https://acme.com/about", content_hash="hash-a"),
        _clean_document(
            "https://acme.com/team", content_hash="hash-b", duplicate_of=["https://acme.com/alias"]
        ),
    ]
    await source_document_db.bulk_insert(db_session, research_run_id=run.id, documents=documents)
    await db_session.commit()

    rows = await source_document_db.get_by_research_run_id(db_session, research_run_id=run.id)
    assert len(rows) == 2
    by_url = {r.normalized_url: r for r in rows}
    team_row = by_url["https://acme.com/team"]
    assert team_row.duplicate_of_urls == ["https://acme.com/alias"]
    assert team_row.etag == '"abc"'
    assert team_row.last_modified == "Mon, 01 Jan 2024 00:00:00 GMT"
    assert team_row.clean_text_length == 9
    assert team_row.original_clean_text_length == 9
    assert team_row.truncated is False
    assert team_row.metadata_ == {"og_title": "Acme"}


async def test_get_by_research_run_id_isolates_by_run(db_session) -> None:
    run_a, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="persist-a", domain="acme.com"
    )
    run_b, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="persist-b", domain="beta.com"
    )
    await source_document_db.bulk_insert(
        db_session,
        research_run_id=run_a.id,
        documents=[_clean_document("https://acme.com/about", content_hash="a")],
    )
    await source_document_db.bulk_insert(
        db_session,
        research_run_id=run_b.id,
        documents=[_clean_document("https://beta.com/about", content_hash="b")],
    )
    await db_session.commit()

    rows_a = await source_document_db.get_by_research_run_id(db_session, research_run_id=run_a.id)
    rows_b = await source_document_db.get_by_research_run_id(db_session, research_run_id=run_b.id)
    assert [r.normalized_url for r in rows_a] == ["https://acme.com/about"]
    assert [r.normalized_url for r in rows_b] == ["https://beta.com/about"]


async def test_unique_constraint_on_run_and_normalized_url(db_session) -> None:
    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="persist-unique", domain="acme.com"
    )
    await source_document_db.bulk_insert(
        db_session,
        research_run_id=run.id,
        documents=[_clean_document("https://acme.com/about", content_hash="a")],
    )
    await db_session.flush()

    with pytest.raises(IntegrityError):
        await source_document_db.bulk_insert(
            db_session,
            research_run_id=run.id,
            documents=[_clean_document("https://acme.com/about", content_hash="a-again")],
        )
        await db_session.flush()


async def test_cascade_delete_removes_source_documents(db_session) -> None:
    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="persist-cascade", domain="acme.com"
    )
    await source_document_db.bulk_insert(
        db_session,
        research_run_id=run.id,
        documents=[_clean_document("https://acme.com/about", content_hash="a")],
    )
    await db_session.commit()

    await db_session.execute(
        text("DELETE FROM sourcing.research_runs WHERE id = :id"), {"id": run.id}
    )
    await db_session.commit()

    rows = await source_document_db.get_by_research_run_id(db_session, research_run_id=run.id)
    assert rows == []


async def test_no_hash_indexes_exist(db_session) -> None:
    """Regression guard for FIX 6: no raw_content_hash/clean_content_hash
    index should exist unless a concrete query justifies adding one."""
    result = await db_session.execute(
        text(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = 'sourcing' AND tablename = 'source_documents'"
        )
    )
    index_names = {row[0] for row in result.fetchall()}
    assert "source_documents_research_run_id_idx" in index_names
    for name in index_names:
        assert "raw_content_hash" not in name
        assert "clean_content_hash" not in name
