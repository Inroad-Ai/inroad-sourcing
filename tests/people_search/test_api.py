"""The HTTP contract of /v1/people-searches: idempotent per request_id, off
by default, the research scopes, and no email address in the body."""

from __future__ import annotations

import pytest

from app.core.settings import settings
from app.pipelines.people_search.api import service as people_api
from tests.test_research_ownership import API, INTEL, as_, client, code, pool  # noqa: F401

pytestmark = pytest.mark.asyncio

BODY = {"request_id": "run-7:0", "who": "Rust maintainers", "where": ["Berlin"]}


@pytest.fixture
def enabled(pool, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "people_search_enabled", True)
    monkeypatch.setattr(people_api, "get_redis_pool", lambda: pool)
    return pool


async def test_the_same_request_id_is_the_same_search(enabled):
    async with client() as c:
        first = await c.post("/v1/people-searches", json=BODY, headers=as_(API))
        again = await c.post("/v1/people-searches", json=BODY, headers=as_(API))

    assert first.status_code == 202 and first.json()["status"] == "pending"
    assert again.json()["id"] == first.json()["id"]
    assert len(enabled.jobs) == 1


async def test_another_callers_search_reads_as_404(enabled):
    async with client() as c:
        created = await c.post("/v1/people-searches", json=BODY, headers=as_(API))
        theirs = await c.get(f"/v1/people-searches/{created.json()['id']}", headers=as_(INTEL))

    assert (theirs.status_code, code(theirs)) == (404, "people_search_not_found")


async def test_off_by_default(pool, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "people_search_enabled", False)
    async with client() as c:
        response = await c.post("/v1/people-searches", json=BODY, headers=as_(API))

    assert (response.status_code, code(response)) == (503, "people_search_disabled")


async def test_the_wrong_scope_is_refused(enabled):
    async with client() as c:
        post = await c.post("/v1/people-searches", json=BODY, headers=as_(API, "research:read"))
        created = await c.post("/v1/people-searches", json=BODY, headers=as_(API))
        get = await c.get(
            f"/v1/people-searches/{created.json()['id']}", headers=as_(API, "research:collect")
        )
        anonymous = await c.post("/v1/people-searches", json=BODY)

    assert (post.status_code, code(post)) == (403, "insufficient_scope")
    assert (get.status_code, code(get)) == (403, "insufficient_scope")
    assert anonymous.status_code == 401


async def test_a_running_search_can_be_asked_to_stop(enabled, monkeypatch):
    from app.pipelines.people_search.core import cancel

    asked: list[str] = []

    async def request(redis, search_id):
        asked.append(search_id)

    monkeypatch.setattr(cancel, "request", request)
    async with client() as c:
        created = await c.post("/v1/people-searches", json=BODY, headers=as_(API))
        path = f"/v1/people-searches/{created.json()['id']}/cancel"
        theirs = await c.post(path, headers=as_(INTEL))
        stopped = await c.post(path, headers=as_(API))

    assert (theirs.status_code, code(theirs)) == (404, "people_search_not_found")
    assert stopped.status_code == 202 and asked == [created.json()["id"]]


async def test_an_email_in_the_body_is_refused(enabled):
    body = {**BODY, "why": "reach me at me@example.com"}
    async with client() as c:
        response = await c.post("/v1/people-searches", json=body, headers=as_(API))

    assert response.status_code == 422 and enabled.jobs == []
    assert "me@example.com" not in response.text
