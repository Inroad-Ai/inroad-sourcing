"""HnPostRecorder (app/services/hn_ingest.py) against real Postgres with a
stand-in matcher: what one post leaves behind for each decision, and that
reading it again adds nothing. The recorder's own commits are savepoints
inside the test's transaction, which is rolled back."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.budget import FeedBudget
from app.domain.signal_identity import (
    ResolutionStatus,
)
from app.domain.signals import SignalFailureCode
from app.services.hn_ingest import HnPostRecorder
from app.services.identity_matcher import MatchStopped
from app.signals.hn import HnPost, parse_item, parse_post
from app.signals.hn_claims import post_url, thread_event_date
from tests.hn_helpers import StubMatcher, decision, hn_thread, savepoint_sessions

pytestmark = pytest.mark.asyncio

THREAD_ID = 1000
POSTED = 1790000000
HEADER = "Acme | Senior Backend Engineer | Remote (EU)"
THREAD = hn_thread(THREAD_ID)  # September 2026: the posts are from 2026-09-21


def post(item_id: int, text: str = f"{HEADER}<p>We build robots.") -> HnPost:
    payload = {"id": item_id, "type": "comment", "parent": THREAD_ID, "time": POSTED, "text": text}
    item = parse_item(json.dumps(payload).encode())
    assert item is not None
    parsed = parse_post(item, thread_id=THREAD_ID)
    assert parsed is not None
    return parsed


# Every post here answers THREAD, so they share its month.
EVENT_DATE = thread_event_date(post(1), THREAD)


def new_id() -> int:
    return uuid.uuid4().int % 10**9


def recorder(db: AsyncSession, matcher: StubMatcher) -> HnPostRecorder:
    return HnPostRecorder(matcher=matcher, sessions=savepoint_sessions(db))


def budget() -> FeedBudget:
    return FeedBudget(max_requests=10, deadline_seconds=30.0)


async def stored(db: AsyncSession, item_id: int) -> dict[str, Any]:
    """Counts and key fields of everything one post left behind."""
    url = post_url(item_id)
    params = {"url": url}
    one = await db.execute(
        text(
            "SELECT i.provider, i.kind, i.publisher_host, "
            "(SELECT count(*) FROM sourcing.signal_source_revisions r "
            " WHERE r.source_item_id = i.id) AS revisions, "
            "(SELECT count(*) FROM sourcing.signal_mentions m "
            " WHERE m.source_item_id = i.id) AS mentions, "
            "(SELECT count(*) FROM sourcing.signal_identity_resolutions d "
            " JOIN sourcing.signal_mentions m ON m.id = d.mention_id "
            " WHERE m.source_item_id = i.id) AS decisions, "
            "(SELECT count(*) FROM sourcing.company_signals s "
            " WHERE s.source_item_id = i.id) AS signals, "
            "(SELECT count(*) FROM sourcing.signal_evidence e "
            " WHERE e.source_item_id = i.id) AS evidence "
            "FROM sourcing.signal_source_items i WHERE i.normalized_url = :url"
        ),
        params,
    )
    row = one.mappings().one_or_none()
    return dict(row) if row else {}


async def test_a_resolved_post_becomes_a_hiring_signal_for_its_domain(db_session):
    item_id = new_id()
    matcher = StubMatcher(ResolutionStatus.RESOLVED)

    record = await recorder(db_session, matcher).record(post(item_id), EVENT_DATE, budget())

    assert record.stored and record.decided_now
    assert record.decision is ResolutionStatus.RESOLVED and record.signal_id is not None
    assert [m.name for m in matcher.asked] == ["Acme"]
    assert await stored(db_session, item_id) == {
        "provider": "hn_hiring",
        "kind": "community_post",
        "publisher_host": "news.ycombinator.com",
        "revisions": 1,
        "mentions": 1,
        "decisions": 1,
        "signals": 1,
        "evidence": 1,
    }
    (signal,) = (
        await db_session.execute(
            text(
                "SELECT s.domain, s.signal_type, s.claim_source, s.evidence_check, "
                "s.publisher_relation, s.participant_basis, s.matched_alias, s.company_site, "
                "s.lifecycle_status, s.created_run_id, r.published_at_source, e.excerpt, "
                "(SELECT count(*) FROM sourcing.signal_status_events v "
                " WHERE v.signal_id = s.id) AS events "
                "FROM sourcing.company_signals s "
                "JOIN sourcing.signal_source_revisions r ON r.id = s.current_revision_id "
                "JOIN sourcing.signal_evidence e ON e.signal_id = s.id WHERE s.id = :id"
            ),
            {"id": record.signal_id},
        )
    ).all()
    assert tuple(signal) == (
        "acme.com",
        "hiring_announcement",
        "self_posted_third_party_site",
        "excerpt_in_fetched_post",
        "third_party",
        "named_subject",
        "Acme",
        "acme.com",
        "active",
        None,
        "provider_item_time",
        HEADER,
        1,
    )


@pytest.mark.parametrize("status", [ResolutionStatus.REJECTED, ResolutionStatus.AMBIGUOUS])
async def test_an_unresolved_post_is_kept_with_its_decision_and_no_signal(db_session, status):
    item_id = new_id()
    record = await recorder(db_session, StubMatcher(status)).record(
        post(item_id), EVENT_DATE, budget()
    )
    assert (record.decision, record.signal_id) == (status, None)
    found = await stored(db_session, item_id)
    assert (found["mentions"], found["decisions"], found["signals"]) == (1, 1, 0)


async def test_reading_a_post_again_decides_nothing_new_and_duplicates_nothing(db_session):
    item_id = new_id()
    matcher = StubMatcher(ResolutionStatus.RESOLVED)
    hn = recorder(db_session, matcher)

    first = await hn.record(post(item_id), EVENT_DATE, budget())
    again = await hn.record(post(item_id), EVENT_DATE, budget())

    assert len(matcher.asked) == 1
    assert (again.decided_now, again.decision) == (False, ResolutionStatus.RESOLVED)
    assert again.signal_id == first.signal_id
    found = await stored(db_session, item_id)
    assert (found["revisions"], found["decisions"], found["signals"], found["evidence"]) == (
        1,
        1,
        1,
        1,
    )


async def test_an_ambiguous_decision_is_retried_only_when_asked(db_session):
    item_id = new_id()
    matcher = StubMatcher(ResolutionStatus.AMBIGUOUS, ResolutionStatus.RESOLVED)
    hn = recorder(db_session, matcher)

    await hn.record(post(item_id), EVENT_DATE, budget())
    kept = await hn.record(post(item_id), EVENT_DATE, budget())
    retried = await hn.record(post(item_id), EVENT_DATE, budget(), retry_ambiguous=True)

    assert (kept.decided_now, kept.decision) == (False, ResolutionStatus.AMBIGUOUS)
    assert (retried.decided_now, retried.decision) == (True, ResolutionStatus.RESOLVED)
    assert retried.signal_id is not None
    found = await stored(db_session, item_id)
    assert (found["decisions"], found["signals"]) == (2, 1)


async def test_an_edited_post_is_a_new_revision_decided_anew(db_session):
    item_id = new_id()
    matcher = StubMatcher(ResolutionStatus.RESOLVED, ResolutionStatus.RESOLVED)
    hn = recorder(db_session, matcher)

    await hn.record(post(item_id), EVENT_DATE, budget())
    await hn.record(post(item_id, f"{HEADER}<p>We build better robots."), EVENT_DATE, budget())

    assert len(matcher.asked) == 2
    found = await stored(db_session, item_id)
    assert (found["revisions"], found["mentions"], found["decisions"], found["signals"]) == (
        2,
        2,
        2,
        1,
    )
    assert found["evidence"] == 2  # one excerpt per revision that makes the claim


async def test_a_post_naming_no_company_is_kept_without_a_mention(db_session):
    item_id = new_id()
    matcher = StubMatcher()
    record = await recorder(db_session, matcher).record(
        post(item_id, "Lead SWE | Toronto"), EVENT_DATE, budget()
    )
    assert (record.stored, record.decision, record.signal_id) == (True, None, None)
    assert matcher.asked == []
    found = await stored(db_session, item_id)
    assert (found["revisions"], found["mentions"]) == (1, 0)


async def test_a_post_with_no_first_line_is_not_kept(db_session):
    item_id = new_id()
    record = await recorder(db_session, StubMatcher()).record(
        post(item_id, "<p>Acme is hiring."), EVENT_DATE, budget()
    )
    assert not record.stored
    assert await stored(db_session, item_id) == {}


async def test_running_out_of_budget_keeps_the_post_for_the_next_pass(db_session):
    item_id = new_id()
    matcher = StubMatcher(
        MatchStopped(SignalFailureCode.BUDGET_EXHAUSTED), ResolutionStatus.RESOLVED
    )
    hn = recorder(db_session, matcher)

    with pytest.raises(MatchStopped):
        await hn.record(post(item_id), EVENT_DATE, budget())
    found = await stored(db_session, item_id)
    assert (found["mentions"], found["decisions"]) == (1, 0)

    record = await hn.record(post(item_id), EVENT_DATE, budget())
    assert (record.decided_now, record.decision) == (True, ResolutionStatus.RESOLVED)
    assert (await stored(db_session, item_id))["signals"] == 1


# --- retiring -------------------------------------------------------------------------

EDITED = f"{HEADER}<p>We build better robots."


async def lifecycle(db: AsyncSession, item_id: int) -> dict[str, tuple[str, str | None]]:
    """domain -> (lifecycle status, invalidation reason) for the post's signals."""
    rows = await db.execute(
        text(
            "SELECT s.domain, s.lifecycle_status, s.invalidation_reason "
            "FROM sourcing.company_signals s "
            "JOIN sourcing.signal_source_items i ON i.id = s.source_item_id "
            "WHERE i.normalized_url = :url"
        ),
        {"url": post_url(item_id)},
    )
    return {domain: (status, reason) for domain, status, reason in rows.all()}


async def test_a_deleted_post_retires_its_signals(db_session):
    item_id = new_id()
    hn = recorder(db_session, StubMatcher(ResolutionStatus.RESOLVED))
    await hn.record(post(item_id), EVENT_DATE, budget())

    assert await hn.remove(item_id) == 1
    assert await lifecycle(db_session, item_id) == {"acme.com": ("invalidated", "source_removed")}
    removed_at = await db_session.scalar(
        text("SELECT removed_at FROM sourcing.signal_source_items WHERE normalized_url = :url"),
        {"url": post_url(item_id)},
    )
    assert removed_at is not None
    assert await hn.remove(item_id) == 0  # already removed


async def test_removing_a_post_never_stored_changes_nothing(db_session):
    assert await recorder(db_session, StubMatcher()).remove(new_id()) == 0


async def test_an_edit_that_now_matches_another_company_retires_the_old_claim(db_session):
    item_id = new_id()
    hn = recorder(
        db_session,
        StubMatcher(ResolutionStatus.RESOLVED, decision(ResolutionStatus.RESOLVED, "globex.com")),
    )
    await hn.record(post(item_id), EVENT_DATE, budget())

    edited = await hn.record(post(item_id, EDITED), EVENT_DATE, budget())

    assert edited.retired == 1
    assert await lifecycle(db_session, item_id) == {
        "acme.com": ("invalidated", "claim_absent_from_revision"),
        "globex.com": ("active", None),
    }


async def test_an_edit_matched_to_the_same_company_keeps_its_claim(db_session):
    item_id = new_id()
    hn = recorder(db_session, StubMatcher(ResolutionStatus.RESOLVED, ResolutionStatus.RESOLVED))
    await hn.record(post(item_id), EVENT_DATE, budget())
    edited = await hn.record(post(item_id, EDITED), EVENT_DATE, budget())
    assert edited.retired == 0
    assert await lifecycle(db_session, item_id) == {"acme.com": ("active", None)}


@pytest.mark.parametrize(
    ("answer", "retired"),
    [(ResolutionStatus.REJECTED, 1), (ResolutionStatus.AMBIGUOUS, 0)],
)
async def test_an_edit_retires_a_claim_only_on_a_final_decision(db_session, answer, retired):
    item_id = new_id()
    hn = recorder(db_session, StubMatcher(ResolutionStatus.RESOLVED, answer))
    await hn.record(post(item_id), EVENT_DATE, budget())

    edited = await hn.record(post(item_id, EDITED), EVENT_DATE, budget())

    assert edited.retired == retired
    status = "invalidated" if retired else "active"
    assert (await lifecycle(db_session, item_id))["acme.com"][0] == status


async def test_an_edit_that_names_no_company_retires_the_claim(db_session):
    item_id = new_id()
    matcher = StubMatcher(ResolutionStatus.RESOLVED)
    hn = recorder(db_session, matcher)
    await hn.record(post(item_id), EVENT_DATE, budget())

    edited = await hn.record(post(item_id, "Lead SWE | Toronto"), EVENT_DATE, budget())

    assert (edited.decision, edited.retired) == (None, 1)
    assert len(matcher.asked) == 1
    assert (await lifecycle(db_session, item_id))["acme.com"] == (
        "invalidated",
        "claim_absent_from_revision",
    )
