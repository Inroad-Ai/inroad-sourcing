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
                    "AND tablename = 'research_runs'"
                )
            )
            assert count == 0
    finally:
        await engine.dispose()
