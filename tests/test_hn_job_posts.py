"""Hacker News job stories (DESIGN.md section 19, "Job stories"): parsing
the title, and one intake run against real Postgres, a fake official API
and a scripted matcher. Every story is synthetic; each test is rolled back."""

from __future__ import annotations

import json
import uuid
from datetime import date
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.signal_identity import ResolutionStatus
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signals import DatePrecision, EventDateBasis
from app.services.hn_client import HnClient
from app.services.hn_ingest import HnPostRecorder
from app.services.hn_job_intake import HnJobIntake
from app.signals.hn import PostParseStatus, parse_item, parse_job_post
from app.signals.hn_claims import JOB_STORY, job_event_date
from tests.hn_helpers import FakeHnApi, StubMatcher, job, savepoint_sessions

RESOLVED = ResolutionStatus.RESOLVED
REJECTED = ResolutionStatus.REJECTED


def parsed(payload: dict[str, Any]):
    item = parse_item(json.dumps(payload).encode())
    assert item is not None
    return parse_job_post(item)


# --- parsing ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "company", "rest"),
    [
        (
            "Nango (YC W23) Is Hiring Across Eng, FDE, Marketing, DevRel",
            "Nango",
            "Across Eng, FDE, Marketing, DevRel",
        ),
        (
            "Autonomous (YC F25) is hiring MTS to build AI agents",
            "Autonomous",
            "MTS to build AI agents",
        ),
        (
            "Flexport Is Hiring a Biz Ops Leader in Office of CEO",
            "Flexport",
            "a Biz Ops Leader in Office of CEO",
        ),
        ("Hazel (YC W24) Is Hiring", "Hazel", None),
        ("9 Mothers (YC P26) Is Hiring in Austin, TX", "9 Mothers", "in Austin, TX"),
    ],
)
def test_the_company_is_what_the_title_names_before_is_hiring(title, company, rest):
    post = parsed(job(1, title, "https://acme.com/careers"))
    assert post is not None
    assert (post.status, post.company_name, post.thread_id) == (
        PostParseStatus.PARSED,
        company,
        None,
    )
    assert post.header == title
    assert post.header_fields == ((rest,) if rest else ())


def test_a_title_that_does_not_say_hiring_names_no_company():
    post = parsed(job(1, "Acme builds robots"))
    assert post is not None
    assert (post.status, post.company_name) == (PostParseStatus.NO_HEADER, None)


def test_the_story_link_comes_first_then_links_in_its_text():
    post = parsed(
        job(
            1,
            "Acme (YC W25) Is Hiring",
            "https://www.ycombinator.com/companies/acme/jobs",
            text='Apply at <a href="https://acme.com/jobs">acme.com</a>',
        )
    )
    assert post is not None
    assert [link.host for link in post.links] == ["www.ycombinator.com", "acme.com"]


@pytest.mark.parametrize(
    "payload",
    [
        {"id": 1, "type": "story", "title": "Acme Is Hiring"},
        {"id": 1, "type": "job", "title": "Acme Is Hiring", "deleted": True},
        {"id": 1, "type": "job"},
    ],
)
def test_only_a_live_job_with_a_title_is_a_job_post(payload):
    assert parsed(payload) is None


def test_a_job_post_is_dated_the_day_it_was_posted():
    post = parsed(job(1, "Acme Is Hiring", "https://acme.com"))
    assert post is not None
    event_date = job_event_date(post)
    assert event_date is not None
    assert (event_date.start, event_date.precision, event_date.basis) == (
        date(2026, 11, 10),
        DatePrecision.DAY,
        EventDateBasis.RELATIVE_TO_PUBLICATION,
    )


# --- one intake run ---------------------------------------------------------------------


class World:
    def __init__(self, db: AsyncSession, stories: dict[int, dict[str, Any]]) -> None:
        self.db = db
        base = uuid.uuid4().int % 10**8 + 10**8
        self.ids = {n: base + n for n in stories}
        self.api = FakeHnApi(
            {self.ids[n]: {**story, "id": self.ids[n]} for n, story in stories.items()},
            job_stories=list(self.ids.values()),
        )

    async def run(self, matcher: StubMatcher) -> Any:
        intake = HnJobIntake(
            client=HnClient(transport=self.api),
            recorder=HnPostRecorder(matcher=matcher, sessions=savepoint_sessions(self.db)),
        )
        return await intake.run()

    async def signals(self) -> list[Any]:
        rows = await self.db.execute(
            text(
                """
                SELECT s.domain, s.signal_type, s.lifecycle_status AS status,
                       s.event_date AS event_start, s.event_date_basis, s.classifier_version
                FROM sourcing.company_signals s
                JOIN sourcing.signal_source_items i ON i.id = s.source_item_id
                WHERE i.normalized_url = ANY(:urls)
                """
            ),
            {"urls": [f"https://news.ycombinator.com/item?id={i}" for i in self.ids.values()]},
        )
        return list(rows.mappings())


async def test_a_resolved_job_story_becomes_a_hiring_signal_dated_by_its_post(db_session):
    world = World(
        db_session, {1: job(1, "Acme (YC W25) Is Hiring Engineers", "https://acme.com/careers")}
    )
    report = await world.run(StubMatcher(RESOLVED))

    assert report.outcome is ProviderOutcome.SUCCEEDED
    assert (report.listed, report.recorded, report.signals) == (1, 1, 1)
    (signal,) = await world.signals()
    assert (signal["domain"], signal["signal_type"]) == ("acme.com", "hiring_announcement")
    assert signal["event_start"] == date(2026, 11, 10)
    assert signal["event_date_basis"] == "relative_to_publication"
    assert signal["classifier_version"] == JOB_STORY.version


async def test_a_second_run_does_not_ask_the_matcher_again(db_session):
    world = World(db_session, {1: job(1, "Acme Is Hiring", "https://acme.com")})
    matcher = StubMatcher(RESOLVED)
    await world.run(matcher)
    again = await world.run(matcher)
    assert len(matcher.asked) == 1
    assert (again.recorded, again.decided, again.signals) == (1, 0, 1)
    assert len(await world.signals()) == 1


async def test_an_unmatched_story_is_kept_without_a_signal(db_session):
    world = World(
        db_session, {1: job(1, "Acme Is Hiring", "https://www.ycombinator.com/companies/acme")}
    )
    report = await world.run(StubMatcher(REJECTED))
    assert (report.recorded, report.signals) == (1, 0)
    assert report.decisions == {"rejected": 1}
    assert await world.signals() == []


async def test_a_deleted_story_retires_its_signal(db_session):
    world = World(db_session, {1: job(1, "Acme Is Hiring", "https://acme.com")})
    await world.run(StubMatcher(RESOLVED))
    world.api.items[world.ids[1]] = {"id": world.ids[1], "type": "job", "deleted": True}
    report = await world.run(StubMatcher())
    assert (report.removed, report.retired) == (1, 1)
    (signal,) = await world.signals()
    assert signal["status"] == "invalidated"


async def test_a_title_without_hiring_is_stored_but_never_matched(db_session):
    world = World(db_session, {1: job(1, "Acme builds robots", "https://acme.com")})
    matcher = StubMatcher()
    report = await world.run(matcher)
    assert matcher.asked == []
    assert (report.recorded, report.signals) == (1, 0)


async def test_a_failed_list_read_fails_the_run(db_session):
    world = World(db_session, {})
    world.api.overrides["/v0/jobstories.json"] = __import__("httpx").Response(503)
    report = await world.run(StubMatcher())
    assert report.outcome is ProviderOutcome.FAILED
    assert report.recorded == 0
