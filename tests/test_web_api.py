"""The agents' web routes: auth, the daily cap and the cache are really applied."""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api import web as web_api
from app.core.database import get_db
from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.domain.olostep import SearchHit
from app.main import app
from tests.a03_helpers import Issuer, trusted
from tests.web_helpers import use_web_client

AGENTS = Issuer("inroad-agents", "k-agents")


class _Redis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def incr(self, key: str) -> int:
        self.store[key] = str(int(self.store.get(key, 0)) + 1)
        return int(self.store[key])

    async def expire(self, key: str, seconds: int) -> None:
        return None

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        self.store[key] = value
        return True

    async def exists(self, *keys: str) -> int:
        return sum(1 for key in keys if key in self.store)


class _Provider:
    queries: list[str] = []

    async def search(self, query: str) -> list[SearchHit]:
        self.queries.append(query)
        return [SearchHit(url=f"https://x.example/{i}", title=str(i)) for i in range(8)]

    async def aclose(self) -> None:
        return None


@pytest.fixture
async def client(db_session, monkeypatch):
    redis, provider = _Redis(), _Provider()
    provider.queries = []
    monkeypatch.setattr(web_api, "get_redis_pool", lambda: redis)
    use_web_client(monkeypatch, lambda **kwargs: provider)
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "web_search_providers", ["olostep"])
    monkeypatch.setattr(settings, "research_collect_callers", ["inroad-agents"])
    monkeypatch.setattr(settings, "research_read_callers", ["inroad-agents"])
    app.dependency_overrides[get_service_auth] = lambda: build_binding(trusted(AGENTS.entry()))
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.redis, c.provider = redis, provider  # type: ignore[attr-defined]
            yield c
    finally:
        app.dependency_overrides.clear()


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer " + AGENTS.token("research:collect")}


async def test_the_daily_cap_is_applied_by_the_route(client, monkeypatch):
    monkeypatch.setattr(settings, "web_search_daily_cap", 1)

    first = await client.post("/v1/web-search", json={"query": "one"}, headers=_headers())
    second = await client.post("/v1/web-search", json={"query": "two"}, headers=_headers())

    assert first.json()["providers"] == ["olostep"]
    assert second.json()["unavailable"] is True and second.json()["results"] == []


async def test_a_repeat_is_served_from_the_cache_whatever_size_is_asked(client, monkeypatch):
    monkeypatch.setattr(settings, "web_search_daily_cap", 0)

    few = await client.post(
        "/v1/web-search", json={"query": "same", "max_results": 2}, headers=_headers()
    )
    many = await client.post(
        "/v1/web-search", json={"query": "same", "max_results": 8}, headers=_headers()
    )

    assert (len(few.json()["results"]), len(many.json()["results"])) == (2, 8)
    assert client.provider.queries == ["same"]  # type: ignore[attr-defined]


async def test_a_page_title_is_kept_short(db_session):
    from app.services import web_pages
    from tests.test_web_pool import _Own

    html = f"<html><head><title>{'T' * 900}</title></head><body><p>{'word ' * 80}</p></body></html>"

    page = await web_pages.read(db_session, "https://long.example/", own=_Own(html), rendered=None)

    assert page.title is not None and len(page.title) == web_pages.MAX_TITLE_CHARS
    assert json.loads(json.dumps({"t": page.title}))


async def test_the_provider_status_shows_counts_and_never_a_key(client, monkeypatch):
    monkeypatch.setattr(settings, "olostep_api_keys", SecretStr("second-secret,third-secret"))
    monkeypatch.setattr(settings, "web_search_daily_cap", 0)
    await client.post("/v1/web-search", json={"query": "one"}, headers=_headers())

    reply = await client.get(
        "/v1/web-providers", headers={"Authorization": "Bearer " + AGENTS.token("research:read")}
    )

    assert reply.status_code == 200
    olostep, firecrawl, tavily = reply.json()["providers"][:3]
    assert (olostep["name"], olostep["keys"], olostep["answered_today"]) == ("olostep", 3, 1)
    assert (firecrawl["keys"], tavily["keys"], tavily["can_read"]) == (0, 0, False)
    assert "secret" not in reply.text and "fake" not in reply.text


async def test_the_provider_status_needs_the_read_scope(client):
    reply = await client.get("/v1/web-providers", headers=_headers())

    assert reply.status_code == 403
