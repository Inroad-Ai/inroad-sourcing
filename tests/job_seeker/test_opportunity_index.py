"""The opportunity index against real Postgres: projection from postings,
identity, expiry, search, and the routes. Every row is synthetic."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.main import app
from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.models.job_posting import JobPosting
from app.pipelines.job_seeker.core.evidence import EvidenceIn, EvidenceType, tokens
from app.pipelines.job_seeker.db import evidence as evidence_db
from app.pipelines.job_seeker.schemas.search import OpportunityRequest
from app.pipelines.job_seeker.services import projection, search
from tests.a03_helpers import Issuer, trusted

NOW = datetime.now(UTC)
AGENTS = Issuer("inroad-agents", "k-agents")


class _Factory:
    """One session, never committed past the test's rollback."""

    def __init__(self, db):
        self.db = db

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *exc):
        return False


async def _board(db, token, domain):
    board = JobBoard(
        id=uuid.uuid4(), provider="ashby", region="global", board_token=token,
        board_token_key=token,
    )  # fmt: skip
    db.add(board)
    await db.flush()
    db.add(
        DomainJobBoard(
            domain=domain, board_id=board.id, first_discovered_at=NOW, last_discovered_at=NOW,
            discovery_source="board_site_link",
        )
    )  # fmt: skip
    await db.flush()
    return board


async def _posting(db, board, ext, title, **kw):
    seen = kw.pop("seen", NOW)
    row = JobPosting(
        board_id=board.id, external_id=ext, title=title,
        source_url=f"https://jobs.example/{ext}", locations=kw.pop("locations", ["Remote"]),
        content_hash=ext, status=kw.pop("status", "open"), first_seen_at=seen,
        last_seen_at=seen, **kw,
    )  # fmt: skip
    db.add(row)
    await db.flush()
    return row


def _item(domain, title, kind=EvidenceType.OPEN_ROLE, ref=None, **kw):
    words = () if kind is EvidenceType.FUNDING else tokens(title)
    return EvidenceIn(
        domain=domain, evidence_type=kind, source=kw.pop("source", "test"),
        external_ref=ref or uuid.uuid4().hex, title=title, url="https://e.example",
        observed_at=kw.pop("observed_at", NOW),
        role_tokens=kw.pop("role_tokens", words),
        **kw,
    )  # fmt: skip


async def test_projection_indexes_open_postings_and_expires_closed_ones(db_session):
    board = await _board(db_session, "proj-oi", "proj-oi.com")
    keep = await _posting(db_session, board, "1", "Backend Engineer", country="PK")
    gone = await _posting(db_session, board, "2", "Data Engineer")
    await projection.run(_Factory(db_session), budget_seconds=30, batch_size=50)

    found = await search.search(db_session, OpportunityRequest(roles=["Backend Engineer"]))
    ours = [i for i in found.items if i.domain == "proj-oi.com"]
    assert len(ours) == 1 and ours[0].tier.value == "open_role"
    assert ours[0].evidence[0].url == keep.source_url

    gone.status = "closed"
    gone.closed_at = NOW
    await db_session.flush()
    await projection.run(_Factory(db_session), budget_seconds=30, batch_size=50)
    again = await search.search(db_session, OpportunityRequest(roles=["Data Engineer"]))
    assert not [i for i in again.items if i.domain == "proj-oi.com"]


async def test_the_same_source_ref_is_one_row(db_session):
    one = _item("dup-oi.com", "Backend Engineer", ref="x", source="s1")
    await evidence_db.upsert_many(db_session, [one, one])
    await evidence_db.upsert_many(db_session, [one])
    out = await search.search(db_session, OpportunityRequest(roles=["Backend Engineer"]))
    assert sum(len(i.evidence) for i in out.items if i.domain == "dup-oi.com") == 1


async def test_stale_evidence_is_not_served(db_session):
    old = _item("old-oi.com", "Backend Engineer", observed_at=NOW - timedelta(days=9))
    await evidence_db.upsert_many(db_session, [old])
    out = await search.search(db_session, OpportunityRequest(roles=["Backend Engineer"]))
    assert not [i for i in out.items if i.domain == "old-oi.com"]
    assert await evidence_db.expire_stale(db_session, now=NOW) >= 1


async def test_a_role_needs_every_word_and_company_evidence_rides_along(db_session):
    await evidence_db.upsert_many(
        db_session,
        [
            _item("a-oi.com", "Senior Backend Engineer"),
            _item("a-oi.com", "Series B", EvidenceType.FUNDING),
            _item("b-oi.com", "Frontend Engineer"),
        ],
    )
    out = await search.search(db_session, OpportunityRequest(roles=["Backend Engineer"]))
    ours = {i.domain: i for i in out.items if i.domain.endswith("-oi.com")}
    assert set(ours) == {"a-oi.com"}
    assert {e.evidence_type.value for e in ours["a-oi.com"].evidence} == {"open_role", "funding"}


async def test_place_rules_drop_only_what_cannot_fit(db_session):
    await evidence_db.upsert_many(
        db_session,
        [
            _item("home-oi.com", "Data Analyst", countries=("AE",)),
            _item("far-oi.com", "Data Analyst", countries=("US",)),
            _item("unk-oi.com", "Data Analyst"),
            _item("onsite-oi.com", "Data Analyst", workplace_type="onsite"),
        ],
    )
    onsite = await search.search(
        db_session,
        OpportunityRequest(roles=["Data Analyst"], onsite=True, locations=["Dubai", "UAE"]),
    )
    got = {i.domain for i in onsite.items if i.domain.endswith("-oi.com")}
    assert got == {"home-oi.com", "unk-oi.com", "onsite-oi.com"}
    remote = await search.search(
        db_session, OpportunityRequest(roles=["Data Analyst"], remote=True)
    )
    got = {i.domain for i in remote.items if i.domain.endswith("-oi.com")}
    assert "onsite-oi.com" not in got and "far-oi.com" in got


async def test_funding_alone_needs_include_early(db_session):
    await evidence_db.upsert_many(
        db_session, [_item("fund-oi.com", "Raised", EvidenceType.FUNDING, countries=("PK",))]
    )
    plain = await search.search(db_session, OpportunityRequest(roles=["Backend Engineer"]))
    assert not [i for i in plain.items if i.domain == "fund-oi.com"]
    early = await search.search(
        db_session, OpportunityRequest(roles=["Backend Engineer"], include_early=True)
    )
    [hit] = [i for i in early.items if i.domain == "fund-oi.com"]
    assert hit.tier.value == "early_signal"


def test_request_rejects_personal_looking_values():
    with pytest.raises(ValueError):
        OpportunityRequest(roles=["a@b.com"])
    with pytest.raises(ValueError):
        OpportunityRequest(roles=["x"], keywords=["https://x.y"])


@pytest.fixture
async def client(db_session, monkeypatch):
    app.dependency_overrides[get_service_auth] = lambda: build_binding(trusted(AGENTS.entry()))
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(settings, "research_read_callers", ["inroad-agents"])
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


def _h(scope="research:read"):
    return {"Authorization": "Bearer " + AGENTS.token(scope)}


async def test_routes_answer_503_while_off_and_work_when_on(client, db_session, monkeypatch):
    body = {"roles": ["Backend Engineer"]}
    r = await client.post("/v1/opportunities/search", json=body, headers=_h())
    assert r.status_code == 503 and r.json()["error"]["code"] == "opportunity_index_disabled"
    monkeypatch.setattr(settings, "opportunity_index_enabled", True)
    await evidence_db.upsert_many(db_session, [_item("route-oi.com", "Backend Engineer")])
    r = await client.post("/v1/opportunities/search", json=body, headers=_h())
    assert r.status_code == 200
    assert "route-oi.com" in [i["domain"] for i in r.json()["items"]]
    cov = await client.get("/v1/opportunities/coverage", headers=_h())
    assert cov.status_code == 200 and cov.json()["rows"]
    assert (
        await client.post("/v1/opportunities/search", json={"roles": []}, headers=_h())
    ).status_code == 422


async def test_routes_need_the_research_read_scope(client, monkeypatch):
    monkeypatch.setattr(settings, "opportunity_index_enabled", True)
    r = await client.post(
        "/v1/opportunities/search", json={"roles": ["x y"]}, headers=_h("people:read")
    )
    assert r.status_code in (401, 403)


async def test_coverage_report_counts_inputs_index_and_searches(db_session):
    from app.pipelines.job_seeker.services import coverage_report

    board = await _board(db_session, "cov-oi", "cov-oi.com")
    await _posting(db_session, board, "1", "Backend Engineer", country="PK", locations=["Lahore"])
    await projection.run(_Factory(db_session), budget_seconds=30, batch_size=50)

    report = await coverage_report.build(db_session)
    assert report["upstream"]["postings"]["open_single_owner_fresh"] >= 1
    assert report["index"]["by_tier"]["open_role"]["companies"] >= 1
    cell = next(
        r for r in report["probe"] if r["place"] == "Pakistan" and r["role"] == "Backend Engineer"
    )
    assert cell["companies"] >= 1 and cell["in_place"] >= 1
    assert len(report["probe"]) == len(coverage_report.PLACES) * len(coverage_report.ROLES)
    text = coverage_report.markdown(report)
    assert "## Searches" in text and "Backend Engineer" in text


async def test_a_scan_that_commits_late_is_still_indexed(db_session):
    """Rows are dated by when their scan began; a slow scan can commit rows
    dated behind a position a faster one already moved past."""
    fast = await _board(db_session, "fast-oi", "fast-oi.com")
    await _posting(db_session, fast, "1", "Backend Engineer")
    await projection.run(_Factory(db_session), budget_seconds=30, batch_size=50)

    slow = await _board(db_session, "slow-oi", "slow-oi.com")
    await _posting(db_session, slow, "1", "Backend Engineer", seen=NOW - timedelta(minutes=30))
    await projection.run(_Factory(db_session), budget_seconds=30, batch_size=50)

    found = await search.search(db_session, OpportunityRequest(roles=["Backend Engineer"]))
    assert {"fast-oi.com", "slow-oi.com"} <= {i.domain for i in found.items}


async def test_a_boards_owners_changing_reindexes_or_expires_its_openings(db_session):
    board = JobBoard(
        id=uuid.uuid4(), provider="ashby", region="global", board_token="own-oi",
        board_token_key="own-oi",
    )  # fmt: skip
    db_session.add(board)
    await db_session.flush()
    await _posting(db_session, board, "1", "Data Analyst")
    await projection.run(_Factory(db_session), budget_seconds=30, batch_size=50)

    def owner(domain):
        return DomainJobBoard(
            domain=domain, board_id=board.id, first_discovered_at=datetime.now(UTC),
            last_discovered_at=NOW, discovery_source="board_site_link",
        )  # fmt: skip

    async def found():
        out = await search.search(db_session, OpportunityRequest(roles=["Data Analyst"]))
        return {i.domain for i in out.items if i.domain.endswith("-oi.com")}

    assert await found() == set()  # no proven owner yet
    db_session.add(owner("own-oi.com"))
    await db_session.flush()
    await projection.run(_Factory(db_session), budget_seconds=30, batch_size=50)
    assert await found() == {"own-oi.com"}

    db_session.add(owner("other-oi.com"))
    await db_session.flush()
    await projection.run(_Factory(db_session), budget_seconds=30, batch_size=50)
    assert await found() == set()  # shared: could be either company's


async def test_one_big_board_cannot_crowd_out_other_companies(db_session):
    await evidence_db.upsert_many(
        db_session,
        [_item("big-oi.com", "Platform Engineer", ref=f"b{i}") for i in range(40)]
        + [_item("small-oi.com", "Platform Engineer", observed_at=NOW - timedelta(days=1))],
    )
    out = await search.search(db_session, OpportunityRequest(roles=["Platform Engineer"], limit=2))
    assert {i.domain for i in out.items} >= {"big-oi.com", "small-oi.com"}


async def test_a_second_projection_waits_for_the_first(db_session, monkeypatch):
    async def held(_db):
        return False

    monkeypatch.setattr(evidence_db, "try_lock", held)
    assert await projection.run(_Factory(db_session), budget_seconds=30) == {"skipped": 1}


async def test_evidence_in_several_countries_counts_once(db_session):
    from app.pipelines.job_seeker.services import coverage_report

    await evidence_db.upsert_many(
        db_session, [_item("two-oi.com", "Backend Engineer", countries=("DE", "GB"))]
    )
    before = (await coverage_report.build(db_session))["index"]["by_tier"]["open_role"]
    await evidence_db.upsert_many(
        db_session, [_item("three-oi.com", "Backend Engineer", countries=("DE", "GB", "FR"))]
    )
    after = (await coverage_report.build(db_session))["index"]["by_tier"]["open_role"]
    assert after["evidence"] - before["evidence"] == 1
    assert after["companies"] - before["companies"] == 1
