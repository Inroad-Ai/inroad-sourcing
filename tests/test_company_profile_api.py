"""GET /v1/company-profile: reads a homepage through the SSRF-safe fetcher
(a fake transport here, never the network) and returns name and description."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import company_profile as profile_api
from app.api import company_research as research_api
from app.core.caller_quota import CallerQuota
from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.main import app
from app.net.fetcher import SafeFetcher
from app.services.company_profile import POLICY, parse_profile
from tests.a03_helpers import Issuer, MemoryRedis, trusted
from tests.mock_transport import StreamingMockTransport, streaming_response

API = Issuer("inroad-api", "k-api")
HOME = (
    b"<html><head><title>Acme Robotics | Warehouse robots</title>"
    b'<meta name="description" content="We build robots for warehouses."></head></html>'
)


def serve(handler):
    app.dependency_overrides[profile_api.get_fetcher] = lambda: SafeFetcher(
        POLICY, transport=StreamingMockTransport(handler)
    )


@pytest.fixture
async def client(monkeypatch):
    app.dependency_overrides[get_service_auth] = lambda: build_binding(trusted(API.entry()))
    redis = MemoryRedis()
    app.dependency_overrides[research_api.get_caller_quota] = lambda: CallerQuota(
        redis, key_prefix="sourcing:research:quota"
    )
    monkeypatch.setattr(settings, "research_read_callers", ["inroad-api"])
    headers = {"Authorization": f"Bearer {API.token('research:read')}"}
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=headers
        ) as c:
            yield c
    finally:
        app.dependency_overrides.clear()


def test_name_prefers_site_name_over_title():
    name, description = parse_profile(
        '<title>Home | Acme</title><meta property="og:site_name" content="Acme Inc">'
        '<meta property="og:description" content="Robots.">'
    )
    assert (name, description) == ("Acme Inc", "Robots.")


async def test_reads_name_and_description(client):
    serve(lambda r: streaming_response(200, content=HOME, headers={"content-type": "text/html"}))
    response = await client.get("/v1/company-profile", params={"domain": "acme.com"})
    body = response.json()
    assert response.status_code == 200
    assert body["name"] == "Acme Robotics"
    assert body["description"] == "We build robots for warehouses."
    assert body["site_url"] == "https://acme.com/"


async def test_unreadable_site_is_404(client):
    serve(lambda r: streaming_response(500))
    response = await client.get("/v1/company-profile", params={"domain": "acme.com"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "company_profile_unavailable"


async def test_page_without_name_is_404(client):
    serve(
        lambda r: streaming_response(
            200, content=b"<html></html>", headers={"content-type": "text/html"}
        )
    )
    response = await client.get("/v1/company-profile", params={"domain": "acme.com"})
    assert response.json()["error"]["code"] == "company_profile_empty"


@pytest.mark.parametrize("domain", ["localhost", "10.0.0.1", "http://acme.com:8080", "a@b.com"])
async def test_non_public_domains_are_refused_before_any_fetch(client, domain):
    def boom(request):
        raise AssertionError("must not fetch")

    serve(boom)
    response = await client.get("/v1/company-profile", params={"domain": domain})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_domain"


async def test_requires_a_service_token():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/v1/company-profile", params={"domain": "acme.com"})).status_code in (
            401,
            503,
        )
