"""The job index as a discovery source, and the refresh cron's board
selection: only open, recently seen postings on boards tied to exactly one
domain, matched on every word of a role."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.core.settings import settings
from app.db import job_reads
from app.domain.company_discovery import CandidateSource, DiscoveryRequest, Resolution
from app.jobs import refresh_job_index
from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.models.job_posting import JobPosting
from app.services.job_index import index_candidates, title_terms

NOW = datetime.now(UTC)


async def _board(db, token, domains, *, checked=None):
    board = JobBoard(
        id=uuid.uuid4(),
        provider="ashby",
        region="global",
        board_token=token,
        board_token_key=token,
        last_checked_at=checked,
    )
    db.add(board)
    await db.flush()
    for domain in domains:
        db.add(
            DomainJobBoard(
                domain=domain,
                board_id=board.id,
                first_discovered_at=NOW,
                last_discovered_at=NOW,
                discovery_source="board_site_link",
            )
        )
    await db.flush()
    return board


async def _posting(db, board, external_id, title, *, seen=NOW, status="open", **fields):
    db.add(
        JobPosting(
            board_id=board.id,
            external_id=external_id,
            title=title,
            source_url=f"https://jobs.ashbyhq.com/{board.board_token}/{external_id}",
            locations=fields.pop("locations", ["Remote"]),
            content_hash=external_id,
            status=status,
            first_seen_at=seen,
            last_seen_at=seen,
            **fields,
        )
    )
    await db.flush()


def test_role_terms_drop_short_words():
    assert title_terms("Backend Engineer") == ["backend", "engineer"]
    assert title_terms("UI/UX Designer") == ["designer"]


async def test_index_offers_fresh_open_postings_of_single_owner_boards(db_session):
    acme = await _board(db_session, "acme-ix", ["acme-ix.com"])
    shared = await _board(db_session, "shared-ix", ["one-ix.com", "two-ix.com"])
    await _posting(
        db_session, acme, "1", "Senior Backend Engineer", country="PK", workplace_type="remote"
    )
    await _posting(db_session, acme, "2", "Frontend Engineer")
    await _posting(db_session, acme, "3", "Backend Engineer II", seen=NOW - timedelta(days=3))
    await _posting(db_session, acme, "4", "Backend Engineer", status="closed", closed_at=NOW)
    await _posting(db_session, shared, "1", "Backend Engineer")

    found = await index_candidates(
        db_session, DiscoveryRequest(roles=("Backend Engineer",), remote=True), now=NOW
    )
    [candidate] = [c for c in found if c.domain and c.domain.endswith("-ix.com")]
    assert (candidate.domain, candidate.source, candidate.resolution) == (
        "acme-ix.com",
        CandidateSource.INDEX,
        Resolution.KNOWN_BOARD,
    )
    assert candidate.posting.title == "Senior Backend Engineer"
    assert (candidate.posting.country, candidate.posting.workplace_type.value) == ("PK", "remote")


async def test_refresh_picks_the_longest_unchecked_single_owner_boards(db_session):
    never = await _board(db_session, "never-ix", ["never-ix.com"])
    old = await _board(db_session, "old-ix", ["old-ix.com"], checked=NOW - timedelta(days=2))
    await _board(db_session, "fresh-ix", ["fresh-ix.com"], checked=NOW)
    await _board(db_session, "shared-rx", ["a-rx.com", "b-rx.com"])

    rows = await job_reads.stale_index_boards(
        db_session, checked_before=NOW - timedelta(hours=12), limit=500
    )
    ours = [r.board_token for r in rows if r.board_token.endswith("-ix")]
    assert ours == [never.board_token, old.board_token]


async def test_refresh_does_nothing_while_disabled(monkeypatch):
    monkeypatch.setattr(settings, "job_index_refresh_enabled", False)

    class Boom:
        def __init__(self, *args, **kwargs):
            raise AssertionError("must not scan while disabled")

    monkeypatch.setattr(refresh_job_index, "JobIngestionService", Boom)
    await refresh_job_index.refresh_job_index({})


def test_refresh_runs_one_at_a_time():
    job = refresh_job_index.cron_job()
    assert job.unique and job.job_id == refresh_job_index.JOB_ID


async def test_postings_in_the_requested_country_come_first(db_session):
    far = await _board(db_session, "far-ix", ["far-ix.com"])
    near = await _board(db_session, "near-ix", ["near-ix.com"])
    await _posting(db_session, far, "1", "Data Analyst", country="US")
    await _posting(
        db_session, near, "1", "Data Analyst", country="AE", seen=NOW - timedelta(hours=2)
    )
    found = await index_candidates(
        db_session,
        DiscoveryRequest(roles=("Data Analyst",), locations=("Dubai", "United Arab Emirates")),
        now=NOW,
    )
    ours = [c.domain for c in found if c.domain and c.domain.endswith("-ix.com")]
    assert ours[:2] == ["near-ix.com", "far-ix.com"]


async def test_licensed_uk_sponsors_lead_for_a_move_to_the_uk(db_session):
    from app.db import uk_sponsors as uk_sponsors_db
    from app.discovery.uk_sponsor_register import parse

    await uk_sponsors_db.replace_register(
        db_session,
        rows=parse(
            "Organisation Name,Town/City,County,Type & Rating,Route\nSponsorix Ltd,London,,,\n"
        ),
        register_date=None,
    )
    plain = await _board(db_session, "plainix", ["plainix.com"])
    sponsor = await _board(db_session, "sponsorix", ["sponsorix.co.uk"])
    await _posting(db_session, plain, "1", "Platform Engineer", country="GB")
    await _posting(
        db_session, sponsor, "1", "Platform Engineer", country="GB", seen=NOW - timedelta(hours=3)
    )
    request = DiscoveryRequest(
        roles=("Platform Engineer",), relocation=True, relocation_places=("UK",)
    )
    found = await index_candidates(db_session, request, now=NOW)
    ours = [c.domain for c in found if c.domain in ("plainix.com", "sponsorix.co.uk")]
    assert ours == ["sponsorix.co.uk", "plainix.com"]
    # Not a UK move: the register plays no part, the newest leads.
    found = await index_candidates(
        db_session, DiscoveryRequest(roles=("Platform Engineer",)), now=NOW
    )
    ours = [c.domain for c in found if c.domain in ("plainix.com", "sponsorix.co.uk")]
    assert ours == ["plainix.com", "sponsorix.co.uk"]
