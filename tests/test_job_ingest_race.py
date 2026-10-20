"""Real concurrency: separate connections/transactions applying scans to the
same board at the same time. Same shape as test_research_run_race.py - the
row lock plus the order-independent rules must give one correct outcome
whatever the interleaving."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db import job_ingest as job_ingest_db
from app.domain.job_board import BoardRef, JobProvider
from tests.ats_helpers import at, discovered, job, scan

DOMAIN = "race-acme.com"


@pytest.fixture
async def engine(test_database_url):
    engine = create_async_engine(test_database_url)
    yield engine
    await engine.dispose()


def unique_ref() -> BoardRef:
    return BoardRef(JobProvider.GREENHOUSE, f"race-{uuid.uuid4().hex[:12]}")


async def apply_committed(engine, ref: BoardRef, board_scan) -> None:
    async with engine.connect() as connection:
        await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            await job_ingest_db.apply_board_scan(
                session,
                research_run_id=None,
                domain=DOMAIN,
                board=discovered(ref),
                scan=board_scan,
            )
            await session.commit()
        finally:
            await session.close()
            await connection.commit()


async def rows(engine, ref: BoardRef, sql: str):
    async with engine.connect() as connection:
        result = await connection.execute(text(sql), {"token": ref.token})
        return result.all()


async def cleanup(engine, ref: BoardRef) -> None:
    async with engine.connect() as connection:
        await connection.execute(
            text("DELETE FROM sourcing.job_boards WHERE board_token = :token"),
            {"token": ref.token},
        )
        await connection.commit()


async def test_concurrent_first_scans_create_one_board_one_link_and_no_duplicate_jobs(engine):
    ref = unique_ref()
    try:
        await asyncio.gather(
            *(
                apply_committed(engine, ref, scan([job("1"), job("2")], observed_at=at(i), ref=ref))
                for i in range(6)
            )
        )
        boards = await rows(
            engine, ref, "SELECT id FROM sourcing.job_boards WHERE board_token = :token"
        )
        postings = await rows(
            engine,
            ref,
            "SELECT p.external_id FROM sourcing.job_postings p "
            "JOIN sourcing.job_boards b ON b.id = p.board_id WHERE b.board_token = :token",
        )
        links = await rows(
            engine,
            ref,
            "SELECT 1 FROM sourcing.domain_job_boards d "
            "JOIN sourcing.job_boards b ON b.id = d.board_id WHERE b.board_token = :token",
        )
        scans = await rows(
            engine,
            ref,
            "SELECT 1 FROM sourcing.job_board_scans s "
            "JOIN sourcing.job_boards b ON b.id = s.board_id WHERE b.board_token = :token",
        )
        assert len(boards) == 1
        assert sorted(r[0] for r in postings) == ["1", "2"]
        assert len(links) == 1
        assert len(scans) == 6
    finally:
        await cleanup(engine, ref)


async def test_concurrent_presence_and_absence_converge_whatever_the_interleaving(engine):
    """A newer presence (5h) racing an older complete absence (3h): applied
    either way round the job ends open with no pending absence streak."""
    for _ in range(5):  # repeat to vary the interleaving
        ref = unique_ref()
        try:
            await apply_committed(engine, ref, scan([job("1")], observed_at=at(0), ref=ref))
            await asyncio.gather(
                apply_committed(engine, ref, scan([job("1")], observed_at=at(5), ref=ref)),
                apply_committed(engine, ref, scan([], observed_at=at(3), ref=ref)),
            )
            state = await rows(
                engine,
                ref,
                "SELECT p.status, p.missed_scans, p.missed_since FROM sourcing.job_postings p "
                "JOIN sourcing.job_boards b ON b.id = p.board_id WHERE b.board_token = :token",
            )
            assert state == [("open", 0, None)]
        finally:
            await cleanup(engine, ref)


async def test_concurrent_absences_count_each_job_at_most_once_per_spaced_scan(engine):
    ref = unique_ref()
    try:
        await apply_committed(engine, ref, scan([job("1")], observed_at=at(0), ref=ref))
        # Five absence scans inside one spacing window: at most one may count.
        await asyncio.gather(
            *(
                apply_committed(engine, ref, scan([], observed_at=at(2, minutes=i), ref=ref))
                for i in range(5)
            )
        )
        state = await rows(
            engine,
            ref,
            "SELECT p.status, p.missed_scans FROM sourcing.job_postings p "
            "JOIN sourcing.job_boards b ON b.id = p.board_id WHERE b.board_token = :token",
        )
        assert state == [("open", 1)]
    finally:
        await cleanup(engine, ref)
