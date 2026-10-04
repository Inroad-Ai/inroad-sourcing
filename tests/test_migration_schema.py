"""Proves the migration lands in sourcing's own schema, not public - the
one thing that must never regress on a database shared with every other
Inroad service (see alembic/env.py's include_name filter)."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.asyncio


async def test_research_runs_table_lives_in_sourcing_schema(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            schema = await connection.scalar(
                text("SELECT schemaname FROM pg_tables WHERE tablename = 'research_runs'")
            )
            assert schema == "sourcing"

            version_schema = await connection.scalar(
                text("SELECT schemaname FROM pg_tables WHERE tablename = 'alembic_version'")
            )
            assert version_schema == "sourcing"
    finally:
        await engine.dispose()


async def test_public_schema_is_untouched(test_database_url):
    """Sourcing's own migrations must never create or alter anything in
    `public` - that's inroad-api's schema on the shared cluster."""
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            count = await connection.scalar(
                text(
                    "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' "
                    "AND tablename IN ("
                    "'research_runs', 'source_documents', "
                    "'structured_facts', 'evidence_excerpts'"
                    ")"
                )
            )
            assert count == 0
    finally:
        await engine.dispose()


async def test_structured_facts_table_lives_in_sourcing_schema(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            schema = await connection.scalar(
                text("SELECT schemaname FROM pg_tables WHERE tablename = 'structured_facts'")
            )
            assert schema == "sourcing"

            columns = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'sourcing' AND table_name = 'structured_facts'"
                )
            )
            column_names = {row[0] for row in columns.fetchall()}
            assert {
                "id",
                "research_run_id",
                "fact_type",
                "value",
                "identity_key",
                "extractor",
                "extractor_version",
                "provider",
                "model",
                "created_at",
            }.issubset(column_names)
            # No subject/predicate/conflict_group_id - deliberately not
            # added (see app/models/structured_fact.py's docstring).
            assert "subject" not in column_names
            assert "predicate" not in column_names
            assert "conflict_group_id" not in column_names
    finally:
        await engine.dispose()


async def test_evidence_excerpts_table_lives_in_sourcing_schema(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            schema = await connection.scalar(
                text("SELECT schemaname FROM pg_tables WHERE tablename = 'evidence_excerpts'")
            )
            assert schema == "sourcing"

            columns = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'sourcing' AND table_name = 'evidence_excerpts'"
                )
            )
            column_names = {row[0] for row in columns.fetchall()}
            assert {
                "id",
                "fact_id",
                "source_document_id",
                "excerpt",
                "chunk_index",
                "start_offset",
                "end_offset",
                "created_at",
            }.issubset(column_names)
    finally:
        await engine.dispose()


async def test_structured_facts_has_no_unique_constraint_on_identity_key(test_database_url):
    """Conflicting facts must coexist - a unique constraint on
    (research_run_id, fact_type, identity_key) would silently destroy one
    of two legitimately-conflicting candidate facts."""
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            count = await connection.scalar(
                text(
                    "SELECT count(*) FROM pg_constraint c "
                    "JOIN pg_class t ON c.conrelid = t.oid "
                    "JOIN pg_namespace n ON t.relnamespace = n.oid "
                    "WHERE n.nspname = 'sourcing' AND t.relname = 'structured_facts' "
                    "AND c.contype = 'u'"
                )
            )
            assert count == 0
    finally:
        await engine.dispose()


async def test_research_runs_has_extraction_summary_column(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            row = await connection.execute(
                text(
                    "SELECT is_nullable, data_type FROM information_schema.columns "
                    "WHERE table_schema = 'sourcing' AND table_name = 'research_runs' "
                    "AND column_name = 'extraction_summary'"
                )
            )
            result = row.fetchone()
            assert result is not None
            is_nullable, data_type = result
            assert is_nullable == "YES"
            assert data_type == "jsonb"
    finally:
        await engine.dispose()


async def test_source_documents_table_lives_in_sourcing_schema(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            schema = await connection.scalar(
                text("SELECT schemaname FROM pg_tables WHERE tablename = 'source_documents'")
            )
            assert schema == "sourcing"

            columns = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'sourcing' AND table_name = 'source_documents'"
                )
            )
            column_names = {row[0] for row in columns.fetchall()}
            assert {
                "id",
                "research_run_id",
                "normalized_url",
                "raw_content_hash",
                "clean_content_hash",
                "clean_text",
                "clean_text_length",
                "original_clean_text_length",
                "truncated",
                "duplicate_of_urls",
                "metadata",
                "raw_size_bytes",
                "etag",
                "last_modified",
            }.issubset(column_names)
    finally:
        await engine.dispose()


async def test_research_runs_has_crawl_summary_column(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            row = await connection.execute(
                text(
                    "SELECT is_nullable, data_type FROM information_schema.columns "
                    "WHERE table_schema = 'sourcing' AND table_name = 'research_runs' "
                    "AND column_name = 'crawl_summary'"
                )
            )
            result = row.fetchone()
            assert result is not None
            is_nullable, data_type = result
            assert is_nullable == "YES"
            assert data_type == "jsonb"
    finally:
        await engine.dispose()
