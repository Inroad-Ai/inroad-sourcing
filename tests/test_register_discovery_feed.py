"""GET /v1/register-discoveries/feed: leads with a domain, by source and age."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.db import register_discoveries as register_db
from app.domain.register_discovery import RegisterEntry
from app.main import app
from tests.a03_helpers import Issuer, trusted

API = Issuer("inroad-api", "k-api")
PATH = "/v1/register-discoveries/feed"


def _headers(scope: str = "signals:read") -> dict[str, str]:
    return {"Authorization": "Bearer " + API.token(scope)}


@pytest.fixture
async def client(db_session, monkeypatch):
    app.dependency_overrides[get_service_auth] = lambda: build_binding(trusted(API.entry()))
    app.dependency_overrides[get_db] = lambda: db_session
    monkeypatch.setattr(settings, "signal_read_callers", ["inroad-api"])
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


async def _seed(db, source: str, key: str, domain: str | None, age_days: int = 1) -> None:
    await register_db.insert_batch(
        db, [RegisterEntry(source, key, f"Co {key}", "US", None, None, None)]
    )
    row = (await register_db.claim_unprocessed(db, source, 50))[-1]
    await register_db.mark_processed(db, row.id, domain)
    row.discovered_at = datetime.now(UTC) - timedelta(days=age_days)
    await db.flush()


async def test_feed_returns_resolved_domains_of_one_source(client, db_session):
    await _seed(db_session, "sec_edgar", "1", "a.com")
    await _seed(db_session, "sec_edgar", "2", None)
    await _seed(db_session, "bluesky", "3", "b.com")

    body = (await client.get(PATH, params={"source": "sec_edgar"}, headers=_headers())).json()

    assert body["total"] == 1
    assert body["items"][0]["domain"] == "a.com"
    assert body["items"][0]["source"] == "sec_edgar"
    assert set(body["items"][0]) == {"domain", "source", "company_name", "country", "discovered_at"}


async def test_feed_honours_days_and_limit_newest_first(client, db_session):
    await _seed(db_session, "sec_edgar", "old", "old.com", age_days=100)
    await _seed(db_session, "sec_edgar", "mid", "mid.com", age_days=10)
    await _seed(db_session, "sec_edgar", "new", "new.com", age_days=1)

    recent = (
        await client.get(PATH, params={"source": "sec_edgar", "days": 30}, headers=_headers())
    ).json()
    assert [i["domain"] for i in recent["items"]] == ["new.com", "mid.com"]

    one = (
        await client.get(PATH, params={"source": "sec_edgar", "limit": 1}, headers=_headers())
    ).json()
    assert [i["domain"] for i in one["items"]] == ["new.com"]


async def test_feed_rejects_bad_params(client):
    for params in (
        {},
        {"source": "Bad Source!"},
        {"source": "x", "days": 0},
        {"source": "x", "limit": 99999},
    ):
        assert (await client.get(PATH, params=params, headers=_headers())).status_code == 422


async def test_feed_needs_a_read_token(client):
    assert (await client.get(PATH, params={"source": "x"})).status_code in (401, 403)
    wrong = await client.get(PATH, params={"source": "x"}, headers=_headers("signals:collect"))
    assert wrong.status_code in (401, 403)
