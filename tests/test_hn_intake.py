"""One intake run (app/services/hn_intake.py) end to end against real
Postgres, a fake official API and a scripted matcher: adopting the thread,
polling on schedule, reading only new posts, the final pass, and what a
failure leaves for the next run. Each test is rolled back."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.hn_schedule import PollKind
from app.domain.signal_identity import ResolutionStatus
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signal_policy import DEFAULT_HN_POLICY
from app.domain.signals import SignalFailureCode
from app.services.hn_client import HnClient
from app.services.hn_ingest import HnPostRecorder
from app.services.hn_intake import HnIntake
from app.services.identity_matcher import MatchStopped
from tests.hn_helpers import USER_PATH, FakeHnApi, StubMatcher, answer, savepoint_sessions, story

pytestmark = pytest.mark.asyncio

RESOLVED = ResolutionStatus.RESOLVED
REJECTED = ResolutionStatus.REJECTED
AMBIGUOUS = ResolutionStatus.AMBIGUOUS


class World:
    """A thread on the fake API, posted `age` ago, with the given posts."""

    def __init__(self, db: AsyncSession, *, age: timedelta, posts: dict[int, str]) -> None:
        self.db = db
        self.thread_id = uuid.uuid4().int % 10**8 + 10**8
        self.posted = int((datetime.now(UTC) - age).timestamp())
        self.posts = dict(posts)
        self.deleted: set[int] = set()
        self.api = FakeHnApi(self._items(), submitted=[self.thread_id])

    def post_ids(self) -> list[int]:
        return [self._id(n) for n in self.posts]

    def add(self, n: int, text: str) -> None:
        self.posts[n] = text
        self.api.items = self._items()

    def delete(self, n: int) -> None:
        self.deleted.add(n)
        self.api.items = self._items()

    async def run(self, matcher: StubMatcher) -> Any:
        self.api.requests.clear()
        sessions = savepoint_sessions(self.db)
        intake = HnIntake(
            client=HnClient(transport=self.api),
            recorder=HnPostRecorder(matcher=matcher, sessions=sessions),
            # The sessions share the test's one connection, so posts are
            # recorded one at a time; in production each has its own.
            policy=replace(DEFAULT_HN_POLICY, record_concurrency=1),
            sessions=sessions,
        )
        return await intake.run()

    async def thread_row(self) -> Any:
        rows = await self.db.execute(
            text("SELECT * FROM sourcing.hn_hiring_threads WHERE thread_id = :id"),
            {"id": self.thread_id},
        )
        return rows.mappings().one_or_none()

    async def age_thread(self, by: timedelta) -> None:
        """Move the stored posting time back, as time passing would."""
        await self._move_back("posted_at", by)

    async def age_last_poll(self, by: timedelta) -> None:
        await self._move_back("last_poll_started_at", by)

    async def _move_back(self, column: str, by: timedelta) -> None:
        await self.db.execute(
            text(
                f"UPDATE sourcing.hn_hiring_threads "
                f"SET {column} = {column} - CAST(:by AS interval) WHERE thread_id = :id"
            ),
            {"by": by, "id": self.thread_id},
        )

    async def signals(self) -> int:
        urls = [f"https://news.ycombinator.com/item?id={self._id(n)}" for n in self.posts]
        return await self.db.scalar(
            text(
                "SELECT count(*) FROM sourcing.company_signals s "
                "JOIN sourcing.signal_source_items i ON i.id = s.source_item_id "
                "WHERE i.normalized_url = ANY(:urls)"
            ),
            {"urls": urls},
        )

    def _id(self, n: int) -> int:
        return self.thread_id + n

    def _items(self) -> dict[int, Any]:
        items: dict[int, Any] = {
            self.thread_id: story(
                self.thread_id,
                "Ask HN: Who is hiring? (October 2026)",
                time=self.posted,
                kids=[self._id(n) for n in self.posts],
            )
        }
        for n, text_ in self.posts.items():
            items[self._id(n)] = {
                "id": self._id(n),
                "type": "comment",
                "parent": self.thread_id,
                "time": self.posted + 60,
                "text": text_,
                **({"deleted": True} if n in self.deleted else {}),
            }
        return items


POSTS = {1: "Acme | Engineer | Remote", 2: "Globex | Designer | NYC", 3: "Lead SWE | Toronto"}


async def test_the_first_run_adopts_the_thread_and_records_every_post(db_session):
    world = World(db_session, age=timedelta(hours=1), posts=POSTS)
    matcher = StubMatcher(RESOLVED, REJECTED)

    report = await world.run(matcher)

    assert (report.thread_id, report.poll, report.outcome) == (
        world.thread_id,
        PollKind.NEW_POSTS,
        ProviderOutcome.SUCCEEDED,
    )
    assert (report.posts_read, report.recorded, report.decided) == (3, 3, 2)
    assert (report.resolved, report.signals, report.unfinished) == (1, 1, 0)
    assert report.decisions == {"resolved": 1, "rejected": 1}
    assert sorted(m.name for m in matcher.asked) == ["Acme", "Globex"]
    assert await world.signals() == 1
    row = await world.thread_row()
    assert row["last_poll_kind"] == "new_posts" and row["last_poll_outcome"] == "succeeded"
    assert sorted(row["seen_item_ids"]) == sorted(world.post_ids())
    assert row["final_pass_at"] is None


async def test_a_run_before_the_next_poll_is_due_does_nothing(db_session):
    world = World(db_session, age=timedelta(hours=1), posts=POSTS)
    await world.run(StubMatcher(RESOLVED, REJECTED))

    report = await world.run(StubMatcher())

    assert (report.thread_id, report.poll, report.outcome) == (world.thread_id, None, None)
    assert world.api.requests == []


async def test_a_due_poll_reads_only_posts_it_has_not_read(db_session):
    world = World(db_session, age=timedelta(hours=1), posts=POSTS)
    await world.run(StubMatcher(RESOLVED, REJECTED))
    world.add(4, "Initech | Engineer | Austin")
    await world.age_last_poll(timedelta(hours=3))
    matcher = StubMatcher(RESOLVED)

    report = await world.run(matcher)

    assert report.poll is PollKind.NEW_POSTS and report.ids_requested == 1
    assert [m.name for m in matcher.asked] == ["Initech"]
    thread_reads = [world.thread_id]
    assert world.api.requested_item_ids() == [*thread_reads, world.thread_id + 4]
    assert await world.signals() == 2


async def test_the_final_pass_rereads_everything_retries_ambiguous_and_closes(db_session):
    world = World(db_session, age=timedelta(days=13, hours=23), posts=POSTS)
    await world.run(StubMatcher(AMBIGUOUS, REJECTED))
    await world.age_thread(timedelta(hours=2))  # now past 14 days
    world.delete(3)
    matcher = StubMatcher(RESOLVED)

    report = await world.run(matcher)

    assert (report.poll, report.outcome) == (PollKind.FINAL, ProviderOutcome.SUCCEEDED)
    assert report.ids_requested == 3 and report.removed == 1
    assert [m.name for m in matcher.asked] == ["Acme"]  # only the ambiguous one again
    assert report.decisions == {"resolved": 1, "rejected": 1}
    assert await world.signals() == 1
    row = await world.thread_row()
    assert row["last_poll_kind"] == "final" and row["final_pass_at"] is not None

    after = await world.run(StubMatcher())
    assert after.poll is None
    # Closed: the next run only looks for a newer thread, and finds none.
    assert [url.path for url in world.api.requests][0] == USER_PATH


async def test_a_run_that_runs_out_of_budget_leaves_the_rest_for_the_next(db_session):
    world = World(db_session, age=timedelta(hours=1), posts=POSTS)
    stopped = MatchStopped(SignalFailureCode.BUDGET_EXHAUSTED)
    first = await world.run(StubMatcher(stopped, stopped))

    assert (first.outcome, first.failure_code) == (
        ProviderOutcome.PARTIAL,
        SignalFailureCode.BUDGET_EXHAUSTED,
    )
    row = await world.thread_row()
    assert row["last_poll_outcome"] == "partial"
    assert len(row["seen_item_ids"]) < 3  # the posts it could not decide are not marked read

    await world.age_last_poll(timedelta(hours=3))
    second = await world.run(StubMatcher(RESOLVED, REJECTED))
    assert second.outcome is ProviderOutcome.SUCCEEDED
    assert await world.signals() == 1


async def test_a_final_pass_that_does_not_finish_keeps_the_thread_open(db_session):
    world = World(db_session, age=timedelta(days=15), posts=POSTS)
    late = MatchStopped(SignalFailureCode.DEADLINE_EXCEEDED)
    report = await world.run(StubMatcher(late, REJECTED))
    assert (report.poll, report.outcome) == (PollKind.FINAL, ProviderOutcome.PARTIAL)
    assert (await world.thread_row())["final_pass_at"] is None


async def test_no_thread_to_be_found_does_nothing(db_session):
    world = World(db_session, age=timedelta(hours=1), posts=POSTS)
    world.api.submitted = []
    report = await world.run(StubMatcher())
    assert (report.thread_id, report.poll, report.outcome) == (None, None, None)
    assert await world.thread_row() is None


async def test_a_failed_lookup_is_reported_and_stores_nothing(db_session):
    world = World(db_session, age=timedelta(hours=1), posts=POSTS)
    world.api.overrides[USER_PATH] = answer(503)
    report = await world.run(StubMatcher())
    assert (report.outcome, report.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.PROVIDER_UNAVAILABLE,
    )
    assert await world.thread_row() is None


async def test_a_thread_that_disappears_fails_the_poll_and_stays_open(db_session):
    world = World(db_session, age=timedelta(hours=1), posts=POSTS)
    await world.run(StubMatcher(RESOLVED, REJECTED))
    await world.age_last_poll(timedelta(hours=3))
    world.api.items[world.thread_id] = None

    report = await world.run(StubMatcher())

    assert (report.outcome, report.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.NOT_FOUND,
    )
    row = await world.thread_row()
    assert (row["last_poll_outcome"], row["last_failure_code"]) == ("failed", "not_found")
    assert row["final_pass_at"] is None


async def test_the_final_pass_retires_the_signals_of_deleted_posts(db_session):
    world = World(db_session, age=timedelta(days=13, hours=23), posts=POSTS)
    await world.run(StubMatcher(RESOLVED, REJECTED))
    await world.age_thread(timedelta(hours=2))
    world.delete(1)

    report = await world.run(StubMatcher())

    assert (report.poll, report.outcome) == (PollKind.FINAL, ProviderOutcome.SUCCEEDED)
    assert (report.removed, report.retired) == (1, 1)
    active = await db_session.scalar(
        text(
            "SELECT count(*) FROM sourcing.company_signals s "
            "JOIN sourcing.signal_source_items i ON i.id = s.source_item_id "
            "WHERE i.normalized_url = :url AND s.lifecycle_status = 'active'"
        ),
        {"url": f"https://news.ycombinator.com/item?id={world.thread_id + 1}"},
    )
    assert active == 0
