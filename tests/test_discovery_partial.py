"""Companies shown while a discovery still runs: each one the moment it is
proven, kept in Redis, and read back only until the run ends."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.service_auth import ServiceCaller, ServiceScope
from app.domain.company_discovery import DiscoveryRequest
from app.schemas.company_discovery import DiscoveredCompany
from app.services import company_discovery_api as api
from app.services.company_discovery import candidate_to_dict
from tests.people_search.test_partial import Redis
from tests.test_company_discovery import (
    _BOARDS,
    _HITS,
    ROLES,
    FakeBoards,
    FakePages,
    _indexed,
    _service,
)

pytestmark = pytest.mark.asyncio

CALLER = ServiceCaller(service="introlee-api", scope=ServiceScope.RESEARCH_READ)
KNOWN = {("greenhouse", "acme"): "acme.com"}


def _searching(seen, **kwargs):
    async def on_found(found):
        seen.append([c.domain for c in found])

    service, _ = _service(
        {'"Backend Engineer"': _HITS},
        known=KNOWN,
        boards=FakeBoards(_BOARDS),
        pages=FakePages(board_sites={"zeta": "zetalabs.io"}),
        **{"on_found": on_found, **kwargs},
    )
    return service


async def _index(request):
    return [_indexed("first.example.com")]


async def test_each_company_is_shown_as_it_passes_and_the_ones_shown_stay():
    seen: list[list[str]] = []
    result = await _searching(seen, index=_index).run(DiscoveryRequest(roles=ROLES))

    assert seen[0] == ["first.example.com"]  # saved openings need no check, so they come first
    assert [len(found) for found in seen] == list(range(1, len(seen) + 1))
    assert all(later[: len(found)] == found for found, later in zip(seen, seen[1:], strict=False))
    assert set(seen[-1]) == {c.domain for c in result.candidates}


async def test_an_excluded_company_is_never_shown():
    seen: list[list[str]] = []
    await _searching(seen).run(DiscoveryRequest(roles=ROLES, exclude_domains=("acme.com",)))
    assert seen and all("acme.com" not in found for found in seen)


async def test_a_relocation_search_shows_nothing_before_the_company_is_checked():
    seen: list[list[str]] = []
    service = _searching(seen, index=_index)
    search, before = service._ats_search, []

    async def ats_search(*args):
        before.extend(seen)
        return await search(*args)

    service._ats_search = ats_search  # type: ignore[method-assign]
    await service.run(DiscoveryRequest(roles=ROLES, relocation=True))
    assert before == []


async def test_a_failing_preview_does_not_fail_the_search():
    async def broken(found):
        raise ConnectionError("redis is down")

    result = await _searching([], on_found=broken).run(DiscoveryRequest(roles=ROLES))
    assert "acme.com" in {c.domain for c in result.candidates}


def _run(status: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), status=status)


@pytest.mark.parametrize(
    ("status", "shown"), [("running", ["first.example.com"]), ("completed", [])]
)
async def test_the_read_carries_them_only_while_the_run_goes(monkeypatch, status, shown):
    run, redis = _run(status), Redis()
    company = DiscoveredCompany.model_validate(candidate_to_dict(_indexed("first.example.com")))
    await api.discovery_partial.write(redis, str(run.id), [company])
    _reads(monkeypatch, run, redis)

    result = await api.get_discovery(None, caller=CALLER, run_id=run.id)
    assert [c.domain for c in result.partial_candidates] == shown
    assert result.candidates == []


async def test_an_unreadable_preview_still_returns_the_run(monkeypatch):
    class Down:
        async def get(self, key):
            raise ConnectionError("redis is down")

    run = _run("running")
    _reads(monkeypatch, run, Down())
    result = await api.get_discovery(None, caller=CALLER, run_id=run.id)
    assert result.id == run.id and result.partial_candidates == []


def _reads(monkeypatch, run, redis) -> None:
    async def get_for_caller(db, **_):
        return run

    monkeypatch.setattr(api.discovery_db, "get_for_caller", get_for_caller)
    monkeypatch.setattr(api, "get_redis_pool", lambda: redis)
    monkeypatch.setattr(
        api,
        "to_result",
        lambda row: api.CompanyDiscoveryResult(
            id=row.id, request_id="r1", status=row.status, created_at=datetime.now(UTC)
        ),
    )
