"""Runtime search: the two tracks (wide index, register), their shared
deadline, failure isolation and merging. No network and no database for the
service tests: the searches are fakes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.db import runtime_search as db_search
from app.db.job_reads import IndexPostingRow
from app.db.runtime_search import RegisterLeadRow
from app.domain.company_discovery import CandidateSource, Resolution
from app.domain.runtime_search import (
    RuntimeSearchPolicy,
    RuntimeSearchRequest,
    SearchTrack,
)
from app.models.register_discovery import RegisterDiscovery
from app.services.runtime_search import RuntimeSearchService
from tests.test_job_index import NOW, _board, _posting

pytestmark = pytest.mark.asyncio

REQUEST = RuntimeSearchRequest(
    roles=("React Developer",), keywords=("react", "typescript"), locations=("Berlin", "Germany")
)


def _row(domain="acme.com", token="acme"):
    return IndexPostingRow(
        domain=domain,
        provider="greenhouse",
        region="us",
        board_token=token,
        external_id="1",
        title="React Developer",
        source_url=f"https://x/{token}",
        locations=["Berlin, Germany"],
        country="DE",
        workplace_type=None,
        employment_type=None,
        posted_at=None,
        description_text="We write React.",
        content_hash="h",
    )


class Recorder:
    def __init__(self, rows=(), error=None, delay=0.0):
        self.rows, self.error, self.delay, self.calls = list(rows), error, delay, []

    async def __call__(self, terms, place, limit, *rest):
        self.calls.append((terms, place, limit, *rest))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.rows


def _service(index=None, register=None, **policy):
    return RuntimeSearchService(
        index_search=index or Recorder(),
        register_search=register or Recorder(),
        policy=RuntimeSearchPolicy(**policy),
    )


async def test_index_search_returns_matching_candidates_with_their_posting():
    index = Recorder([_row()])
    result = await _service(index=index).search(REQUEST)
    [found] = result.candidates
    assert (found.track, found.domain) == (SearchTrack.INDEX, "acme.com")
    candidate = found.candidate
    assert (candidate.ats_provider, candidate.origin) == ("greenhouse", "index")
    # Carries what CandidateProof needs to let it through untouched.
    assert candidate.resolution is Resolution.KNOWN_BOARD
    assert candidate.posting is not None and candidate.posting.description_text
    assert found.evidence_url == "https://x/acme"
    terms, place, limit, seen_since = index.calls[0]
    assert terms == ["React Developer", "react", "typescript"]
    assert (place, limit) == ("Berlin", 20)
    assert datetime.now(UTC) - seen_since == pytest.approx(
        timedelta(days=7), abs=timedelta(minutes=1)
    )


async def test_register_search_returns_leads():
    register = Recorder([RegisterLeadRow("lead.io", "Lead React Ltd", "DE", "sec")])
    result = await _service(register=register).search(REQUEST)
    [found] = result.candidates
    assert (found.track, found.domain, found.company_name) == (
        SearchTrack.REGISTER,
        "lead.io",
        "Lead React Ltd",
    )
    assert found.candidate.source is CandidateSource.COMPANY_SITE
    assert found.candidate.origin == "register"
    assert register.calls[0][1] == "Germany"


async def test_timeout_does_not_block():
    slow = Recorder([_row()], delay=5)
    fast = Recorder([RegisterLeadRow("lead.io", "Lead", "DE", "sec")])
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await _service(index=slow, register=fast, timeout_seconds=0.2).search(REQUEST)
    assert loop.time() - start < 2
    assert result.failed_tracks == ["index"]
    assert [c.domain for c in result.candidates] == ["lead.io"]


async def test_track_failure_does_not_kill_others():
    index = Recorder(error=RuntimeError("secret page text"))
    register = Recorder([RegisterLeadRow("lead.io", "Lead", "DE", "sec")])
    result = await _service(index=index, register=register).search(REQUEST)
    assert result.failed_tracks == ["index"]
    assert [c.domain for c in result.candidates] == ["lead.io"]


async def test_dedup_by_domain():
    index = Recorder([_row("same.com", "a"), _row("same.com", "b")])
    register = Recorder([RegisterLeadRow("same.com", "Same", "DE", "sec")])
    result = await _service(index=index, register=register).search(REQUEST)
    assert [c.domain for c in result.candidates] == ["same.com"]


async def test_no_terms_means_nothing_to_search_for():
    index = Recorder()
    await _service(index=index).search(RuntimeSearchRequest(roles=()))
    assert index.calls[0][0] == []


async def test_index_reads_match_title_or_description_of_open_single_owner_boards(db_session):
    acme = await _board(db_session, "rt-acme", ["rt-acme.com"])
    shared = await _board(db_session, "rt-shared", ["rt-one.com", "rt-two.com"])
    await _posting(db_session, acme, "1", "Frontend Engineer", description_text="We use React.")
    await _posting(db_session, acme, "2", "Chef", description_text="Kitchen")
    await _posting(db_session, shared, "1", "React Developer")
    await _posting(db_session, acme, "3", "React Lead", status="closed", closed_at=NOW)
    since = NOW - timedelta(days=7)
    rows = await db_search.search_job_index(
        db_session, title_terms=["react"], location=None, limit=20, seen_since=since
    )
    mine = [r for r in rows if r.domain.startswith("rt-")]
    assert [(r.domain, r.title) for r in mine] == [("rt-acme.com", "Frontend Engineer")]
    # The row carries the posting, so discovery needs no board read for it.
    assert (mine[0].external_id, mine[0].description_text) == ("1", "We use React.")
    assert (
        await db_search.search_job_index(
            db_session, title_terms=[], location=None, limit=20, seen_since=since
        )
        == []
    )


async def test_index_reads_use_a_seven_day_window(db_session):
    board = await _board(db_session, "rt-window", ["rt-window.com"])
    await _posting(db_session, board, "fresh", "React Dev", seen=NOW - timedelta(days=6))
    await _posting(db_session, board, "stale", "React Lead", seen=NOW - timedelta(days=8))
    rows = await db_search.search_job_index(
        db_session,
        title_terms=["react"],
        location=None,
        limit=20,
        seen_since=NOW - RuntimeSearchPolicy().index_window,
    )
    assert [r.external_id for r in rows if r.domain == "rt-window.com"] == ["fresh"]


async def test_register_reads_need_a_domain_and_a_keyword_and_follow_the_country(db_session):
    def lead(ext, name, country, domain, hint=None):
        return RegisterDiscovery(
            source="rt-test",
            external_id=ext,
            company_name=name,
            country=country,
            industry_hint=hint,
            domain=domain,
        )

    db_session.add_all(
        [
            lead("1", "Reactive GmbH", "Germany", "reactive.de"),
            lead("2", "Reactive Ltd", "Ireland", "reactive.ie"),
            lead("3", "Reactive NoSite", "Germany", None),
            lead("4", "Quiet Co", "Germany", "quiet.de", hint="react consulting"),
            lead("5", "Other Co", "Germany", "other.de"),
        ]
    )
    await db_session.flush()
    rows = await db_search.search_register_leads(
        db_session, keywords=["react"], country="Germany", limit=20
    )
    assert sorted(r.domain for r in rows if r.source == "rt-test") == ["quiet.de", "reactive.de"]
    anywhere = await db_search.search_register_leads(
        db_session, keywords=["react"], country=None, limit=20
    )
    assert "reactive.ie" in [r.domain for r in anywhere]
