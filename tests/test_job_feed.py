"""The open-postings feed inroad-intelligence reads, against a real
Postgres: what it carries, how it pages, and what it refuses."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db import job_ingest as job_ingest_db
from app.domain.job_board import (
    BoardDiscoverySource,
    BoardRef,
    JobProvider,
    WorkplaceType,
)
from app.services import job_feed
from tests.ats_helpers import at, discovered, job, scan

BOARD = BoardRef(JobProvider.GREENHOUSE, "feedco")
DOMAIN = "feedco.example"


async def ingest(db: AsyncSession, jobs, observed_at) -> None:  # type: ignore[no-untyped-def]
    await job_ingest_db.apply_board_scan(
        db,
        research_run_id=None,
        domain=DOMAIN,
        board=discovered(BOARD, BoardDiscoverySource.CAREERS_PAGE_LINK, None),
        scan=scan(jobs, observed_at=observed_at, ref=BOARD),
    )


async def ours(page) -> list:  # type: ignore[no-untyped-def]
    """This test's own postings: the database is shared with other tests."""
    return [item for item in page.items if item.domain == DOMAIN]


async def test_the_feed_carries_the_posting_and_its_company(db_session):
    await ingest(
        db_session,
        [
            job(
                "ENG-1",
                title="Senior Backend Engineer",
                description_text="We use Python, Django and Postgres.",
                locations=("Lahore",),
                workplace_type=WorkplaceType.REMOTE,
            )
        ],
        at(1),
    )

    page = await job_feed.feed(db_session, limit=100, cursor=None)

    (item,) = await ours(page)
    assert item.domain == DOMAIN
    assert item.title == "Senior Backend Engineer"
    assert item.description == "We use Python, Django and Postgres."
    assert item.locations == ["Lahore"]
    assert item.workplace_type == "remote"
    assert item.provider == JobProvider.GREENHOUSE.value
    assert page.next_cursor is not None


async def test_a_posting_with_no_description_still_appears(db_session):
    await ingest(db_session, [job("ENG-2", title="Platform Engineer")], at(1))

    page = await job_feed.feed(db_session, limit=100, cursor=None)

    (item,) = await ours(page)
    assert item.description is None


async def test_paging_by_cursor_reads_each_posting_once(db_session):
    await ingest(db_session, [job("ENG-3", title="First")], at(1))
    await ingest(db_session, [job("ENG-4", title="Second")], at(2))

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(20):
        page = await job_feed.feed(db_session, limit=1, cursor=cursor)
        if not page.items:
            break
        seen += [item.external_id for item in page.items if item.domain == DOMAIN]
        cursor = page.next_cursor

    assert seen == ["ENG-3", "ENG-4"]


async def test_since_starts_at_a_time_instead_of_a_cursor(db_session):
    await ingest(db_session, [job("ENG-5", title="Older")], at(1))
    await ingest(db_session, [job("ENG-6", title="Newer")], at(5))

    page = await job_feed.feed(db_session, limit=100, cursor=None, since=at(5))

    assert [item.external_id for item in await ours(page)] == ["ENG-6"]


async def test_cursor_and_since_together_are_refused(db_session):
    with pytest.raises(AppError) as caught:
        await job_feed.feed(db_session, limit=10, cursor="abc", since=at(1))
    assert caught.value.code == "invalid_position"


async def test_an_unreadable_cursor_is_refused(db_session):
    with pytest.raises(AppError) as caught:
        await job_feed.feed(db_session, limit=10, cursor="not-a-cursor")
    assert caught.value.code == "invalid_cursor"


async def test_the_page_size_is_bounded(db_session):
    with pytest.raises(AppError) as caught:
        await job_feed.feed(db_session, limit=job_feed.MAX_FEED_PAGE_SIZE + 1, cursor=None)
    assert caught.value.code == "invalid_limit"
