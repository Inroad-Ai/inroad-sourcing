"""Proves create_or_get_existing is safe under a real concurrent race, not
just safe when called twice in sequence from the same session - two
separate connections/sessions insert with the same request_id at the same
time, and exactly one must win. This is why idempotency can't be a
SELECT-then-INSERT: two coroutines both seeing 'no row yet' would both
proceed to insert and collide on the UNIQUE constraint instead of one of
them cleanly detecting the other's row."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db import research_run as research_run_db

pytestmark = pytest.mark.asyncio


async def test_concurrent_create_with_same_request_id_creates_only_one_row(test_database_url):
    engine = create_async_engine(test_database_url)
    try:

        async def attempt() -> tuple[str, bool]:
            async with engine.connect() as connection:
                await connection.begin()
                session = AsyncSession(bind=connection, expire_on_commit=False)
                try:
                    run, created = await research_run_db.create_or_get_existing(
                        session,
                        caller_service="inroad-api",
                        request_id="race-request",
                        domain="race.com",
                    )
                    return str(run.id), created
                finally:
                    await session.close()
                    await connection.commit()

        results = await asyncio.gather(attempt(), attempt(), attempt(), attempt(), attempt())

        run_ids = {run_id for run_id, _ in results}
        created_flags = [created for _, created in results]

        assert len(run_ids) == 1, "all concurrent attempts must resolve to the same run"
        assert created_flags.count(True) == 1, "exactly one attempt creates the row"
        assert created_flags.count(False) == 4

        async with engine.connect() as connection:
            count = await connection.scalar(
                text("SELECT count(*) FROM sourcing.research_runs WHERE request_id = :rid"),
                {"rid": "race-request"},
            )
            assert count == 1
            await connection.execute(
                text("DELETE FROM sourcing.research_runs WHERE request_id = :rid"),
                {"rid": "race-request"},
            )
            await connection.commit()
    finally:
        await engine.dispose()
