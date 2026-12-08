"""POST /v1/job-index/search: postings found by a chip's filters."""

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
from tests.a03_helpers import Issuer, trusted

API = Issuer("inroad-api", "k-api")
PATH = "/v1/job-index/search"
NOW = datetime.now(UTC)


@pytest.fixture
async def client(db_session, monkeypatch):
    app.dependency_overrides[get_service_auth] = lambda: build_binding(trusted(API.entry()))
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(settings, "research_read_callers", ["inroad-api"])
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


def _headers(scope: str = "research:read") -> dict[str, str]:
    return {"Authorization": "Bearer " + API.token(scope)}


async def _board(db, token, domain):
    board = JobBoard(
        id=uuid.uuid4(),
        provider="greenhouse",
        region="global",
        board_token=token,
        board_token_key=token,
    )
    db.add(board)
    await db.flush()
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


async def _posting(db, board, key, title, *, age_days=1, **fields):
    posted = NOW - timedelta(days=age_days)
    db.add(
        JobPosting(
            board_id=board.id,
            external_id=key,
            title=title,
            source_url=f"https://boards.greenhouse.io/{board.board_token}/jobs/{key}",
            locations=fields.pop("locations", ["London, UK"]),
            content_hash=key,
            status="open",
            first_seen_at=posted,
            last_seen_at=NOW,
            posted_at=posted,
            **fields,
        )
    )
    await db.flush()


async def _seed(db):
    acme = await _board(db, "acme-js", "acme-js.com")
    await _posting(
        db,
        acme,
        "1",
        "Senior Backend Engineer",
        country="GB",
        description_text="We use Spring Boot and Docker. " + "x" * 400,
    )
    await _posting(db, acme, "2", "Backend Engineer", age_days=10, country="GB")
    await _posting(db, acme, "3", "Frontend Engineer", country="GB")
    other = await _board(db, "remote-js", "remote-js.com")
    await _posting(
        db,
        other,
        "1",
        "Platform Engineer",
        locations=["Remote"],
        workplace_type="remote",
        country="US",
        description_text="Postgres and Kubernetes",
    )


async def _search(client, **body):
    response = await client.post(PATH, json=body, headers=_headers())
    assert response.status_code == 200, response.text
    return response.json()["results"]


async def test_roles_match_every_word_and_only_the_last_week(client, db_session):
    await _seed(db_session)
    found = await _search(client, roles=["Backend Engineer"])
    assert [r["title"] for r in found if r["domain"] == "acme-js.com"] == [
        "Senior Backend Engineer"
    ]


async def test_max_age_days_widens_the_window(client, db_session):
    await _seed(db_session)
    found = await _search(client, roles=["Backend Engineer"], max_age_days=30)
    assert sorted(r["title"] for r in found if r["domain"] == "acme-js.com") == [
        "Backend Engineer",
        "Senior Backend Engineer",
    ]


async def test_keywords_match_title_or_description(client, db_session):
    await _seed(db_session)
    spring = await _search(client, keywords=["spring boot"])
    assert [r["title"] for r in spring] == ["Senior Backend Engineer"]
    postgres = await _search(client, keywords=["postgres"])
    assert [r["domain"] for r in postgres] == ["remote-js.com"]


async def test_location_filters(client, db_session):
    await _seed(db_session)
    assert [r["domain"] for r in await _search(client, remote=True)] == ["remote-js.com"]
    assert {r["domain"] for r in await _search(client, country=["GB"])} == {"acme-js.com"}
    assert {r["domain"] for r in await _search(client, city="london")} == {"acme-js.com"}


async def test_result_carries_posting_details_and_a_short_snippet(client, db_session):
    await _seed(db_session)
    [row] = await _search(client, keywords=["spring boot"])
    assert row["provider"] == "greenhouse" and row["city"] == "London"
    assert row["country"] == "GB" and row["posting_date"]
    assert row["url"].startswith("https://boards.greenhouse.io/")
    assert len(row["description_snippet"]) == 200


async def test_no_filters_returns_nothing(client, db_session):
    await _seed(db_session)
    assert await _search(client) == []


async def test_max_results_caps_the_answer(client, db_session):
    await _seed(db_session)
    assert len(await _search(client, keywords=["engineer"], max_results=1)) == 1


async def test_wrong_scope_is_refused(client):
    response = await client.post(PATH, json={}, headers=_headers("signals:read"))
    assert response.status_code in (401, 403)


async def test_unknown_fields_are_refused(client):
    response = await client.post(PATH, json={"user_id": "x"}, headers=_headers())
    assert response.status_code == 422
