"""Proves the migration lands in sourcing's own schema, not public - the
one thing that must never regress on a database shared with every other
Introlee service (see alembic/env.py's include_name filter)."""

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
                    "'structured_facts', 'evidence_excerpts', "
                    "'job_boards', 'job_postings', 'job_board_scans', 'domain_job_boards', "
                    "'signal_runs', 'signal_collection_states', 'signal_provider_attempts', "
                    "'signal_source_items', 'signal_source_revisions', 'company_signals', "
                    "'signal_evidence', 'signal_status_events', 'signal_source_absences', "
                    "'signal_sources', 'signal_mentions', 'signal_identity_resolutions', "
                    "'hn_hiring_threads', "
                    "'people_runs', 'people_collection_states', 'people_provider_attempts', "
                    "'people_pages', 'people_page_revisions', 'persons', 'person_affiliations', "
                    "'person_roles', 'contact_channels', 'people_evidence', "
                    "'person_listing_absences', 'people_suppressions', 'people_erasure_requests', "
                    "'people_page_observations'"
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


JOB_TABLES = ("job_boards", "job_postings", "job_board_scans", "domain_job_boards")


async def _scalar(test_database_url, sql: str, **params):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            return await connection.scalar(text(sql), params)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("table", JOB_TABLES)
async def test_job_ingestion_tables_live_in_sourcing_schema_only(test_database_url, table):
    schemas = await _scalar(
        test_database_url,
        "SELECT array_agg(schemaname) FROM pg_tables WHERE tablename = :t",
        t=table,
    )
    assert schemas == ["sourcing"]


async def test_job_ingestion_foreign_keys_never_leave_the_sourcing_schema(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT t.relname, rn.nspname FROM pg_constraint c "
                    "JOIN pg_class t ON c.conrelid = t.oid "
                    "JOIN pg_namespace n ON t.relnamespace = n.oid "
                    "JOIN pg_class r ON c.confrelid = r.oid "
                    "JOIN pg_namespace rn ON r.relnamespace = rn.oid "
                    "WHERE c.contype = 'f' AND n.nspname = 'sourcing' "
                    "AND t.relname = ANY(:tables)"
                ),
                {"tables": list(JOB_TABLES)},
            )
            referenced_schemas = {schema for _table, schema in rows.fetchall()}
            assert referenced_schemas == {"sourcing"}
    finally:
        await engine.dispose()


async def test_job_postings_identity_is_unique_per_board(test_database_url):
    unique_columns = await _scalar(
        test_database_url,
        "SELECT array_agg(a.attname ORDER BY a.attnum) FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
        "WHERE c.conname = 'job_postings_board_id_external_id_key'",
    )
    assert unique_columns == ["board_id", "external_id"]


async def test_job_boards_identity_includes_provider_region_and_token_key(test_database_url):
    unique_columns = await _scalar(
        test_database_url,
        "SELECT array_agg(a.attname ORDER BY a.attnum) FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
        "WHERE c.conname = 'job_boards_provider_region_token_key'",
    )
    assert unique_columns == ["provider", "region", "board_token_key"]


async def test_scan_run_fk_is_set_null_so_job_history_outlives_runs(test_database_url):
    action = await _scalar(
        test_database_url,
        "SELECT confdeltype::text FROM pg_constraint "
        "WHERE conrelid = 'sourcing.job_board_scans'::regclass "
        "AND confrelid = 'sourcing.research_runs'::regclass",
    )
    assert action == "n"  # SET NULL


async def test_research_runs_has_nullable_jobs_summary_column(test_database_url):
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            row = await connection.execute(
                text(
                    "SELECT is_nullable, data_type FROM information_schema.columns "
                    "WHERE table_schema = 'sourcing' AND table_name = 'research_runs' "
                    "AND column_name = 'jobs_summary'"
                )
            )
            assert row.fetchone() == ("YES", "jsonb")
    finally:
        await engine.dispose()


async def test_migration_adds_no_speculative_tables(test_database_url):
    names = await _scalar(
        test_database_url,
        "SELECT array_agg(tablename ORDER BY tablename) FROM pg_tables "
        "WHERE schemaname = 'sourcing'",
    )
    assert names == sorted(
        [
            "alembic_version",
            "research_runs",
            "source_documents",
            "structured_facts",
            "evidence_excerpts",
            *JOB_TABLES,
            # PR #7 (company signals); their own checks are in test_signal_migration.py.
            "company_signals",
            "signal_collection_states",
            "signal_evidence",
            "signal_provider_attempts",
            "signal_runs",
            "signal_source_absences",
            "signal_source_items",
            "signal_source_revisions",
            "signal_sources",
            "signal_status_events",
            # Hacker News hiring posts (370d96a80107, 0f1927bd7c61).
            "signal_identity_resolutions",
            "signal_mentions",
            "hn_hiring_threads",
            # The shared pool of pages and facts agents read (dd892127b560).
            "web_pages",
            "web_findings",
            # The funding index (a7c3e9f1b5d2), a read model over funding signals.
            "funding_index_progress",
            "funding_round_sources",
            "funding_rounds",
            # Runs of the scheduled sources (c3e8a5d1f7b2).
            "intake_runs",
            # Investor portfolios (b9d4f2a6c8e1).
            "investor_reads",
            "portfolio_entries",
            # PR #8 (people and contact evidence); see test_people_migration.py.
            "contact_channels",
            "people_collection_states",
            "people_erasure_requests",
            "people_evidence",
            "people_page_observations",
            # Company discovery (c4f1d2a9e7b3).
            "company_discovery_runs",
            # Customer search for the founder journey (b7c4e2a9f1d3).
            "customer_searches",
            # A founder's own website, read to suggest the product (d8a3f6c2e941).
            "product_reads",
            # Explore the industry (a3c7e9f1b2d4).
            "industry_companies_raw",
            "industry_labels",
            "industry_refreshes",
            # Industries people asked for (74aed7ba403f).
            "industry_definitions",
            # News results per industry (c3e7a91f5b20).
            "industry_news_hits",
            # Words the model matched to an industry (f3c8a1d9e2b4).
            "industry_aliases",
            # Local places copied from Overture Maps (e6a9c3d7f5b1).
            "place_areas",
            "places",
            # The UK register of licensed sponsors, a visa-evidence label.
            "uk_licensed_sponsors",
            # Register discovery leads (c3a7e19d5b42) and the Bluesky cursor (d8f1b6a24c97).
            "register_discoveries",
            "bluesky_intake_state",
            "ats_boards",
            # The opportunity index (db3462346957), a read model over postings and signals.
            "opportunity_evidence",
            "opportunity_index_progress",
            "api_quota_usage",
            "people_page_revisions",
            "people_pages",
            "people_provider_attempts",
            "people_runs",
            "people_searches",
            "people_suppressions",
            "person_affiliations",
            "person_listing_absences",
            "person_roles",
            "persons",
        ]
    )
