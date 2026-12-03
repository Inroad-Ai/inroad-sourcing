"""Domain query catalog and its read endpoints. No network."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.discovery import domain_query_catalog as catalog
from app.domain.domain_query import QueryCategory
from app.main import app
from tests.a03_helpers import Issuer, trusted

API = Issuer("inroad-api", "k-api")
ALLOWED_FILTER_KEYS = {
    "industry",
    "country",
    "city",
    "region",
    "signal",
    "days",
    "source",
    "role_keyword",
    "workplace",
    "visa",
    "threshold",
}


def _headers(scope: str = "signals:read") -> dict[str, str]:
    return {"Authorization": f"Bearer {API.token(scope)}"}


@pytest.fixture
async def client(monkeypatch):
    app.dependency_overrides[get_service_auth] = lambda: build_binding(trusted(API.entry()))
    monkeypatch.setattr(settings, "signal_read_callers", ["inroad-api"])
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


def test_catalog_slugs_are_unique_and_filters_use_known_keys():
    queries = catalog.get_catalog()
    assert len({q.slug for q in queries}) == len(queries) >= 25
    assert {q.category for q in queries} == set(QueryCategory)
    for q in queries:
        assert q.filters and set(q.filters) <= ALLOWED_FILTER_KEYS


def test_get_by_slug():
    assert catalog.get_by_slug("ai-amsterdam").filters["city"] == "Amsterdam"
    assert catalog.get_by_slug("nope") is None


async def test_list_returns_the_catalog_and_filters_by_category(client):
    everything = await client.get("/v1/domain-queries", headers=_headers())
    assert everything.status_code == 200
    assert len(everything.json()) == len(catalog.get_catalog())
    signals = await client.get(
        "/v1/domain-queries", params={"category": "signal"}, headers=_headers()
    )
    assert {q["category"] for q in signals.json()} == {"signal"}


async def test_unknown_category_is_rejected(client):
    response = await client.get(
        "/v1/domain-queries", params={"category": "nope"}, headers=_headers()
    )
    assert response.status_code == 422


async def test_get_one_and_404(client):
    ok = await client.get("/v1/domain-queries/ai-amsterdam", headers=_headers())
    assert ok.status_code == 200
    assert ok.json() == {
        "slug": "ai-amsterdam",
        "label": "AI companies in Amsterdam",
        "category": "industry_location",
        "filters": {"industry": "ai", "country": "NL", "city": "Amsterdam"},
    }
    assert (await client.get("/v1/domain-queries/nope", headers=_headers())).status_code == 404


async def test_requires_a_service_token_with_read_scope(client):
    assert (await client.get("/v1/domain-queries")).status_code in (401, 403)
    wrong = await client.get("/v1/domain-queries", headers=_headers("people:read"))
    assert wrong.status_code in (401, 403)
