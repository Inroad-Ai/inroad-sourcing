"""The shared web pool: keys switch, providers fall back, the run budget and
each provider's abilities are respected, and no key ever reaches Redis or
the logs."""

from __future__ import annotations

import asyncio
import logging

import pytest
from pydantic import SecretStr

from app.core.settings import settings, web_provider_keys
from app.domain.web_provider import (
    SearchHit,
    WebAuthError,
    WebBudgetExceeded,
    WebCallBudget,
    WebOutOfCredits,
    WebRejected,
    WebUnavailable,
    key_id,
)
from app.net import web_access
from tests.test_failover_and_gate import MemoryRedis
from tests.web_helpers import use_web_client

pytestmark = pytest.mark.asyncio


class Fake:
    """A provider client whose answers are scripted per key."""

    def __init__(self, log: list[tuple[str, str, str]], name: str, script: dict, **kwargs) -> None:
        self.log, self.name, self.script = log, name, script
        self.key, self.budget = kwargs["api_key"], kwargs["budget"]
        self.closed = False

    def _answer(self, action: str):
        self.log.append((self.name, self.key, action))
        self.budget.reserve()
        outcome = self.script.get(self.key, "ok")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def search(self, query: str) -> list[SearchHit]:
        outcome = self._answer("search")
        return [SearchHit(url=f"https://{self.name}.example/{query}")] if outcome == "ok" else []

    async def scrape(self, url: str) -> str:
        self._answer("read")
        return f"# read by {self.name}"

    async def aclose(self) -> None:
        self.closed = True


class Calls(list):
    """Every call the fakes received, plus each provider's scripted answers."""

    scripts: dict[str, dict]


@pytest.fixture
def calls(monkeypatch):
    log = Calls()
    scripts: dict[str, dict] = {"olostep": {}, "firecrawl": {}, "tavily": {}}
    for name in scripts:
        use_web_client(
            monkeypatch,
            lambda name=name, **kwargs: Fake(log, name, scripts[name], **kwargs),
            name,
        )
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr("o-1"))
    monkeypatch.setattr(settings, "olostep_api_keys", SecretStr("o-2"))
    monkeypatch.setattr(settings, "firecrawl_api_keys", SecretStr("f-1"))
    monkeypatch.setattr(settings, "tavily_api_keys", SecretStr("t-1"))
    monkeypatch.setattr(settings, "web_search_providers", ["olostep", "firecrawl", "tavily"])
    monkeypatch.setattr(settings, "web_read_providers", ["olostep", "firecrawl"])
    log.scripts = scripts
    return log


def _pool(redis=None, calls: int = 10) -> web_access.WebAccess:
    web = web_access.open_web(redis, WebCallBudget(calls))
    assert web is not None
    return web


async def test_with_one_working_key_only_the_first_provider_is_asked(calls):
    web = _pool()

    hits = await web.search("acme")

    assert [h.url for h in hits] == ["https://olostep.example/acme"]
    assert calls == [("olostep", "o-1", "search")]
    assert web.answered == {"olostep": 1}


async def test_a_key_out_of_credits_is_set_aside_and_the_next_key_answers(calls):
    calls.scripts["olostep"]["o-1"] = WebOutOfCredits("http_402")
    redis = MemoryRedis()
    web = _pool(redis)

    await web.search("one")
    await web.search("two")

    assert calls == [
        ("olostep", "o-1", "search"),
        ("olostep", "o-2", "search"),
        ("olostep", "o-2", "search"),
    ]
    # Another run, on another worker, skips the spent key from the start.
    calls.clear()
    await _pool(redis).search("three")
    assert calls == [("olostep", "o-2", "search")]
    assert f"web:key:olostep:{key_id('o-1')}:empty" in redis.data
    assert not any("o-1" in name for name in redis.data)


async def test_a_refused_key_is_set_aside_and_never_logged(calls, caplog):
    caplog.set_level(logging.DEBUG)
    calls.scripts["olostep"]["o-1"] = WebAuthError("http_401")
    redis = MemoryRedis()

    assert await _pool(redis).scrape("https://acme.example/") == "# read by olostep"

    assert f"web:key:olostep:{key_id('o-1')}:refused" in redis.data
    assert "web.key_set_aside" in caplog.text
    assert "o-1" not in caplog.text


async def test_when_every_key_is_spent_the_next_provider_answers(calls):
    calls.scripts["olostep"]["o-1"] = WebOutOfCredits("http_402")
    calls.scripts["olostep"]["o-2"] = WebOutOfCredits("http_402")
    web = _pool()

    hits = await web.search("acme")

    assert [h.url for h in hits] == ["https://firecrawl.example/acme"]
    assert [c[0] for c in calls] == ["olostep", "olostep", "firecrawl"]
    assert web.answered == {"firecrawl": 1}


async def test_a_provider_that_is_down_passes_the_call_on_and_keeps_its_keys(calls):
    calls.scripts["olostep"]["o-1"] = WebUnavailable("breaker_open")
    redis = MemoryRedis()

    assert await _pool(redis).scrape("https://acme.example/") == "# read by firecrawl"

    assert calls == [("olostep", "o-1", "read"), ("firecrawl", "f-1", "read")]
    assert not any(name.startswith("web:key:") for name in redis.data)


async def test_a_search_only_provider_is_never_asked_to_read(calls, monkeypatch):
    monkeypatch.setattr(settings, "web_read_providers", ["olostep", "tavily"])
    calls.scripts["olostep"]["o-1"] = WebUnavailable("timeout")
    web = _pool()

    assert web.read_providers == ["olostep"]
    with pytest.raises(WebUnavailable):
        await web.scrape("https://acme.example/")
    assert {c[0] for c in calls} == {"olostep"}


async def test_tavily_still_searches_when_the_others_are_down(calls):
    calls.scripts["olostep"]["o-1"] = WebUnavailable("timeout")
    calls.scripts["firecrawl"]["f-1"] = WebUnavailable("http_504")

    hits = await _pool().search("acme")

    assert [h.url for h in hits] == ["https://tavily.example/acme"]


async def test_a_spent_run_budget_stops_at_once(calls):
    calls.scripts["olostep"]["o-1"] = WebBudgetExceeded("run web budget of 0 spent")
    with pytest.raises(WebBudgetExceeded):
        await _pool().search("acme")
    assert len(calls) == 1


async def test_the_run_budget_counts_calls_on_every_provider(calls):
    calls.scripts["olostep"]["o-1"] = WebUnavailable("timeout")
    web = _pool(calls=1)

    with pytest.raises(WebBudgetExceeded):
        await web.search("acme")
    assert web.budget.calls == 1


class SlowRedis(MemoryRedis):
    """Like a real Redis: every read gives other tasks a turn."""

    async def exists(self, key):
        await asyncio.sleep(0)
        return await super().exists(key)


async def test_searches_at_the_same_time_all_skip_a_key_already_set_aside(calls):
    # A founder search sends its searches together. The ones that start while the
    # first is still reading Redis must not use the dead keys it is about to learn of.
    calls.scripts["olostep"]["o-1"] = WebAuthError("http_401")
    calls.scripts["olostep"]["o-2"] = WebAuthError("http_401")
    redis = SlowRedis()
    for key in ("o-1", "o-2"):
        await web_access.WebKeyState(redis).mark("olostep", key_id(key), "refused")
    web = _pool(redis, calls=6)

    found = await asyncio.gather(*(web.search(f"q{n}") for n in range(6)))

    assert all(hits for hits in found)
    assert {c[0] for c in calls} == {"firecrawl"}
    assert web.budget.calls == 6


async def test_calls_a_dead_key_refuses_do_not_spend_the_run_budget(calls):
    # Refused and out-of-credit calls are not billed, so the run keeps its budget
    # for the provider that answers.
    calls.scripts["olostep"]["o-1"] = WebAuthError("http_401")
    calls.scripts["olostep"]["o-2"] = WebOutOfCredits("http_402")
    web = _pool(SlowRedis(), calls=6)

    found = await asyncio.gather(*(web.search(f"q{n}") for n in range(6)))

    assert [hits[0].url for hits in found] == [f"https://firecrawl.example/q{n}" for n in range(6)]
    assert web.answered == {"firecrawl": 6}
    assert web.budget.calls == 6


async def test_a_page_no_provider_can_read_is_not_retried_elsewhere(calls):
    calls.scripts["olostep"]["o-1"] = WebRejected("scrape returned no markdown")
    with pytest.raises(WebRejected):
        await _pool().scrape("https://acme.example/empty")
    assert calls == [("olostep", "o-1", "read")]


async def test_a_bad_search_answer_moves_on_to_the_next_provider(calls):
    calls.scripts["olostep"]["o-1"] = WebRejected("search returned malformed JSON")
    assert [h.url for h in await _pool().search("acme")] == ["https://firecrawl.example/acme"]


async def test_the_last_error_is_raised_when_nothing_answers(calls, monkeypatch):
    monkeypatch.setattr(settings, "web_search_providers", ["olostep"])
    calls.scripts["olostep"]["o-1"] = WebAuthError("http_401")
    calls.scripts["olostep"]["o-2"] = WebAuthError("http_403")
    with pytest.raises(WebAuthError):
        await _pool().search("acme")


async def test_one_provider_view_shares_keys_and_clients(calls):
    web = _pool()
    only = web.only("firecrawl")

    await only.search("acme")
    await web.aclose()

    assert only.search_providers == ["firecrawl"] and only.read_providers == ["firecrawl"]
    assert calls == [("firecrawl", "f-1", "search")]
    assert web.answered == {"firecrawl": 1}


async def test_clients_are_built_once_per_key_and_all_closed(calls, monkeypatch):
    built: list[Fake] = []
    original = web_access.PROVIDERS["olostep"].build

    def tracking(**kwargs):
        client = original(**kwargs)
        built.append(client)
        return client

    use_web_client(monkeypatch, tracking)
    web = _pool()
    await web.search("a")
    await web.scrape("https://acme.example/")
    await web.aclose()

    assert len(built) == 1 and built[0].closed


async def test_no_key_anywhere_means_no_pool(monkeypatch):
    for name in ("olostep_api_key", "olostep_api_keys", "firecrawl_api_keys", "tavily_api_keys"):
        monkeypatch.setattr(settings, name, SecretStr(""))
    assert web_access.open_web(None, WebCallBudget(3)) is None
    assert web_access.web_configured() is False


async def test_keys_are_read_in_order_without_blanks_or_repeats(monkeypatch):
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr("a"))
    monkeypatch.setattr(settings, "olostep_api_keys", SecretStr(" b, ,a,c "))
    monkeypatch.setattr(settings, "firecrawl_api_keys", SecretStr(""))
    assert web_provider_keys("olostep") == ["a", "b", "c"]
    assert web_provider_keys("firecrawl") == []
    assert web_provider_keys("unknown") == []


async def test_an_unknown_provider_name_in_the_order_is_ignored(calls, monkeypatch):
    monkeypatch.setattr(settings, "web_search_providers", ["bing", "firecrawl"])
    web = _pool()
    assert web.search_providers == ["firecrawl"]


async def test_the_spent_key_waits_for_the_next_utc_day():
    from datetime import UTC, datetime

    from app.core.web_keys import WebKeyState

    class Recording(MemoryRedis):
        async def set(self, key, value, nx=False, ex=None):
            self.ttl = ex
            return await super().set(key, value, nx=nx, ex=ex)

    redis = Recording()
    state = WebKeyState(redis, clock=lambda: datetime(2026, 12, 24, 23, 0, tzinfo=UTC))
    await state.mark("olostep", "abc", "empty")
    assert redis.ttl == 3600
    await state.mark("olostep", "abc", "refused")
    assert redis.ttl == 24 * 3600


async def test_redis_trouble_never_blocks_a_call(calls):
    class Broken:
        def __getattr__(self, name):
            async def boom(*args, **kwargs):
                raise ConnectionError

            return boom

    calls.scripts["olostep"]["o-1"] = WebOutOfCredits("http_402")
    web = web_access.WebAccess(
        web_access._Shared(
            [web_access._Provider(web_access.PROVIDERS["olostep"], ["o-1", "o-2"])],
            budget=WebCallBudget(5),
            key_state=web_access.WebKeyState(Broken()),
            max_attempts=2,
        ),
        search=["olostep"],
        read=["olostep"],
    )

    assert [h.url for h in await web.search("acme")] == ["https://olostep.example/acme"]
    await web.search("again")
    assert calls[-1] == ("olostep", "o-2", "search")
