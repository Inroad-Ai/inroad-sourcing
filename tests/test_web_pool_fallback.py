"""Fallback through the shared web pool with the five real clients, the network
replaced by one fake that answers as each provider does: every kind of failure,
many keys per provider, and random mixes of both."""

from __future__ import annotations

import logging
import random
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.settings import settings, web_provider_limits
from app.domain.web_provider import (
    WebCallBudget,
    WebError,
    WebUnavailable,
    key_id,
)
from app.net import provider_http, web_access
from app.net.firecrawl import FirecrawlClient
from app.net.keenable import KeenableClient
from app.net.olostep import OlostepClient
from app.net.tavily import TavilyClient
from app.net.tinyfish import TinyFishClient
from tests.test_failover_and_gate import MemoryRedis

pytestmark = pytest.mark.asyncio

PROVIDERS = ["tinyfish", "keenable", "olostep", "firecrawl", "tavily"]
READERS = [p for p in PROVIDERS if p != "tavily"]
HOSTS = {
    "api.search.tinyfish.ai": "tinyfish",
    "api.fetch.tinyfish.ai": "tinyfish",
    "api.keenable.ai": "keenable",
    "api.olostep.com": "olostep",
    "api.firecrawl.dev": "firecrawl",
    "api.tavily.com": "tavily",
}
ALLOWANCE_USED = {
    "error": {
        "code": "RATE_LIMIT_EXCEEDED",
        "details": {"reason": "free_allowance_exhausted", "window_seconds": 86400},
    }
}
TOO_FAST = {
    "error": {
        "code": "RATE_LIMIT_EXCEEDED",
        "details": {"limit": 30, "unit": "requests", "window_seconds": 60},
    }
}


def good(provider: str, action: str) -> httpx.Response:
    hit = {"url": f"https://{provider}.example/"}
    page = f"# {provider}"
    bodies: dict[str, dict[str, Any]] = {
        "tinyfish": {"results": [hit] if action == "search" else [{"text": page}]},
        "keenable": {"results": [hit] if action == "search" else [{"content": page}]},
        "tavily": {"results": [hit]},
        "olostep": {"result": {"links": [hit], "markdown_content": page}},
        "firecrawl": {"data": {"web": [hit], "markdown": page}},
    }
    return httpx.Response(200, json=bodies[provider])


def empty(provider: str) -> httpx.Response:
    bodies: dict[str, dict[str, Any]] = {
        "olostep": {"result": {"links": []}},
        "firecrawl": {"data": {"web": []}},
    }
    return httpx.Response(200, json=bodies.get(provider, {"results": []}))


class Network:
    """A reply may be set for one key ("tinyfish-1") or a whole provider."""

    def __init__(self) -> None:
        self.replies: dict[str, httpx.Response | Exception] = {}
        self.sent: list[str] = []  # the key of every request, in order
        self.urls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        provider = HOSTS[request.url.host]
        key = request.headers.get("X-API-Key") or request.headers["Authorization"].split()[1]
        self.sent.append(key)
        self.urls.append(str(request.url))
        reading = "fetch" in request.url.host or "fetch" in request.url.path
        reading = reading or "scrape" in request.url.path
        reply = self.replies.get(key, self.replies.get(provider))
        if isinstance(reply, Exception):
            raise reply
        if reply is None:
            return good(provider, "read" if reading else "search")
        return httpx.Response(reply.status_code, content=reply.content, headers=reply.headers)


@pytest.fixture
def net(monkeypatch):
    network = Network()
    monkeypatch.setattr(
        provider_http, "HostContainedTransport", lambda hosts: httpx.MockTransport(network)
    )

    async def no_sleep(seconds: float) -> None:
        return None

    for client in (TinyFishClient, KeenableClient, OlostepClient, FirecrawlClient, TavilyClient):
        monkeypatch.setitem(client.__init__.__kwdefaults__, "sleep", no_sleep)
    for provider in PROVIDERS:
        keys = SecretStr(f"{provider}-1,{provider}-2")
        monkeypatch.setattr(settings, f"{provider}_api_keys", keys)
    return network


def order(monkeypatch, *names: str) -> None:
    monkeypatch.setattr(settings, "web_search_providers", list(names))
    monkeypatch.setattr(settings, "web_read_providers", [n for n in names if n != "tavily"])


async def run(action: str, redis: Any = None, budget: int = 20) -> tuple[str, str]:
    """One call through a fresh pool: who answered, and the pool's error if not."""
    web = web_access.open_web(redis, WebCallBudget(budget))
    assert web is not None
    try:
        if action == "search":
            hits = await web.search("acme")
            return (hits[0].url.split("//")[1].split(".")[0] if hits else "empty"), ""
        return (await web.scrape("https://acme.example/")).removeprefix("# "), ""
    except WebError as exc:
        return "", type(exc).__name__
    finally:
        await web.aclose()


# name: (reply to the first key, what the pool does, requests made with it)
FAILURES: dict[str, tuple[httpx.Response | Exception, str, int]] = {
    "no_credits": (httpx.Response(402), "next_key", 1),
    "key_refused": (httpx.Response(401), "next_key", 1),
    "rate_limited": (httpx.Response(429), "next_provider", 2),
    "server_error": (httpx.Response(500), "next_provider", 2),
    "bad_gateway": (httpx.Response(502), "next_provider", 2),
    "unavailable": (httpx.Response(503), "next_provider", 2),
    "overloaded": (httpx.Response(529), "next_provider", 2),
    "gateway_timeout": (httpx.Response(504), "next_provider", 1),
    "slow": (httpx.ReadTimeout("slow"), "next_provider", 2),
    "no_connection": (httpx.ConnectError("down"), "next_provider", 2),
    "bad_request": (httpx.Response(400), "rejected", 1),
    "not_json": (httpx.Response(200, content=b"<html>"), "rejected", 1),
}


CALLS = [("search", p) for p in PROVIDERS] + [("read", p) for p in READERS]


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize(("action", "first"), CALLS)
async def test_each_failure_on_each_provider(net, monkeypatch, action, first, failure):
    reply, expected, attempts = FAILURES[failure]
    if first == "tavily" and failure == "no_credits":
        reply = httpx.Response(432)  # Tavily's own status for a spent plan
    second = "tinyfish" if first == "keenable" else "keenable"
    order(monkeypatch, first, second)
    net.replies[f"{first}-1"] = reply
    redis = MemoryRedis()

    answered, error = await run(action, redis)

    aside = [name for name in redis.data if name.startswith("web:key:")]
    used = [f"{first}-1"] * attempts
    if expected == "next_key":
        assert (answered, net.sent) == (first, [*used, f"{first}-2"])
        assert len(aside) == 1 and key_id(f"{first}-1") in aside[0]
        return
    assert aside == []
    if expected == "rejected" and action == "read":
        assert (error, net.sent) == ("WebRejected", used)
    else:
        assert (answered, net.sent) == (second, [*used, f"{second}-1"])


@pytest.mark.parametrize("action", ["search", "read"])
async def test_tinyfish_tells_a_used_up_allowance_from_too_many_calls(net, monkeypatch, action):
    order(monkeypatch, "tinyfish", "keenable")
    net.replies["tinyfish-1"] = httpx.Response(429, json=ALLOWANCE_USED)

    assert await run(action) == ("tinyfish", "")
    assert net.sent == ["tinyfish-1", "tinyfish-2"]  # no retry: the next key at once

    net.sent.clear()
    net.replies["tinyfish-1"] = httpx.Response(429, json=TOO_FAST, headers={"Retry-After": "1"})
    assert await run(action) == ("keenable", "")
    assert net.sent == ["tinyfish-1", "tinyfish-1", "keenable-1"]


@pytest.mark.parametrize(
    ("provider", "body"),
    [
        ("tinyfish", {"results": [], "errors": [{"url": "u", "error": "bot_blocked"}]}),
        # A failed entry may still carry some text: it is not the page.
        ("keenable", {"results": [{"status": "failed", "content": "Access denied"}]}),
        ("keenable", {"results": [{"error": {"code": "page_not_found"}, "content": "Not found"}]}),
        ("tinyfish", {"results": [{"text": "  "}]}),
        ("keenable", {"results": [{"status": "ok", "content": "  "}]}),
        ("firecrawl", {"success": False}),
        ("olostep", {"result": {}}),
    ],
)
async def test_a_page_reported_as_failed_inside_a_200_is_a_rejection(
    net, monkeypatch, provider, body
):
    order(monkeypatch, provider)
    net.replies[provider] = httpx.Response(200, json=body)

    assert await run("read") == ("", "WebRejected")


async def test_many_keys_are_walked_in_order_and_the_spent_ones_remembered(net, monkeypatch):
    order(monkeypatch, "tinyfish", "keenable")
    monkeypatch.setattr(settings, "tinyfish_api_keys", SecretStr("a,b,c,d"))
    net.replies["a"] = httpx.Response(402)
    net.replies["b"] = httpx.Response(401)
    net.replies["c"] = httpx.Response(429, json=ALLOWANCE_USED)
    redis = MemoryRedis()

    assert await run("search", redis) == ("tinyfish", "")
    assert net.sent == ["a", "b", "c", "d"]

    net.sent.clear()
    assert await run("search", redis) == ("tinyfish", "")
    assert net.sent == ["d"]  # another run, or worker, starts at the working key


async def test_with_every_key_of_every_provider_spent_nothing_more_is_sent(net, monkeypatch):
    order(monkeypatch, *PROVIDERS)
    for provider in PROVIDERS:
        net.replies[provider] = httpx.Response(432 if provider == "tavily" else 402)
    redis = MemoryRedis()

    assert await run("search", redis) == ("", "WebOutOfCredits")
    assert net.sent == [f"{p}-{n}" for p in PROVIDERS for n in (1, 2)]

    net.sent.clear()
    assert await run("search", redis) == ("", "WebUnavailable")
    assert net.sent == []


async def test_the_budget_stops_the_walk_part_way(net, monkeypatch):
    order(monkeypatch, *PROVIDERS)
    for provider in PROVIDERS:
        net.replies[provider] = httpx.Response(500)

    assert await run("search", budget=3) == ("", "WebBudgetExceeded")
    assert len(net.sent) == 3


async def test_no_result_is_final_unless_the_switch_is_on(net, monkeypatch):
    order(monkeypatch, "tinyfish", "keenable")
    net.replies["tinyfish"] = empty("tinyfish")

    assert await run("search") == ("empty", "")
    assert net.sent == ["tinyfish-1"]

    net.sent.clear()
    monkeypatch.setattr(settings, "web_fallback_on_no_result", True)
    assert await run("search") == ("keenable", "")
    assert net.sent == ["tinyfish-1", "keenable-1"]


@pytest.mark.parametrize("first", PROVIDERS)
async def test_every_provider_hands_an_empty_search_on_when_the_switch_is_on(
    net, monkeypatch, first
):
    monkeypatch.setattr(settings, "web_fallback_on_no_result", True)
    second = "tinyfish" if first == "keenable" else "keenable"
    order(monkeypatch, first, second)
    net.replies[first] = empty(first)

    assert await run("search") == (second, "")


@pytest.mark.parametrize("action", ["search", "read"])
async def test_only_one_more_provider_is_asked(net, monkeypatch, action):
    monkeypatch.setattr(settings, "web_fallback_on_no_result", True)
    order(monkeypatch, "tinyfish", "keenable", "olostep")
    for provider in ("tinyfish", "keenable"):
        nothing = empty(provider) if action == "search" else httpx.Response(400)
        net.replies[provider] = nothing

    expected = ("empty", "") if action == "search" else ("", "WebRejected")
    assert await run(action) == expected
    assert net.sent == ["tinyfish-1", "keenable-1"]


async def test_a_provider_that_is_down_does_not_count_as_the_second_try(net, monkeypatch):
    monkeypatch.setattr(settings, "web_fallback_on_no_result", True)
    order(monkeypatch, "tinyfish", "keenable", "olostep")
    net.replies["tinyfish"] = empty("tinyfish")
    net.replies["keenable"] = httpx.Response(504)

    assert await run("search") == ("olostep", "")
    assert net.sent == ["tinyfish-1", "keenable-1", "olostep-1"]


@pytest.mark.parametrize("action", ["search", "read"])
async def test_the_second_try_never_turns_an_answer_into_a_spent_budget(net, monkeypatch, action):
    monkeypatch.setattr(settings, "web_fallback_on_no_result", True)
    order(monkeypatch, "tinyfish", "keenable")
    net.replies["tinyfish"] = empty("tinyfish") if action == "search" else httpx.Response(400)

    expected = ("empty", "") if action == "search" else ("", "WebRejected")
    assert await run(action, budget=1) == expected
    assert net.sent == ["tinyfish-1"]


def expected_outcome(
    action: str, providers: list[str], states: dict[str, str], switch: bool
) -> str:
    """The pool's rules, written a second time and apart from the pool."""
    nothing: list[str] = []
    refused = False
    last = "WebUnavailable"
    for provider in providers:
        if len(nothing) == 2:
            break
        if action == "read" and provider == "tavily":
            continue
        for key in (f"{provider}-1", f"{provider}-2"):
            state = states[key]
            if state == "ok":
                return provider
            if state == "spent":
                last = "WebOutOfCredits"
                continue
            if state == "refused":
                last = "WebAuthError"
                continue
            if state == "empty" and action == "search":
                if not switch:
                    return "empty"
                nothing.append("empty")
            elif state in ("empty", "rejected"):
                last = "WebRejected"
                if action == "read":
                    if not switch:
                        return "WebRejected"
                    refused = True
                    nothing.append("rejected")
            else:
                last = "WebUnavailable"
            break
    if "empty" in nothing:
        return "empty"
    return "WebRejected" if refused else last


@pytest.mark.parametrize("seed", range(10))
async def test_random_mixes_of_failures(net, monkeypatch, seed):
    states_to_reply = {
        "spent": httpx.Response(402),
        "refused": httpx.Response(401),
        "down": httpx.Response(504),
        "rejected": httpx.Response(400),
    }
    rng = random.Random(seed)
    for case in range(60):
        providers = rng.sample(PROVIDERS, rng.randint(1, 5))
        action = rng.choice(["search", "read"])
        if action == "read" and providers == ["tavily"]:
            continue
        switch = rng.random() < 0.5
        states = {
            f"{p}-{n}": rng.choice(["ok", "empty", *states_to_reply])
            for p in PROVIDERS
            for n in (1, 2)
        }
        net.replies.clear()
        net.sent.clear()
        for key, state in states.items():
            provider = key.split("-")[0]
            if state == "empty":
                # An empty page is a 200 with nothing in it.
                net.replies[key] = empty(provider)
            elif state != "ok":
                status = 432 if (provider, state) == ("tavily", "spent") else None
                net.replies[key] = httpx.Response(status) if status else states_to_reply[state]
        order(monkeypatch, *providers)
        monkeypatch.setattr(settings, "web_fallback_on_no_result", switch)

        answered, error = await run(action, MemoryRedis())

        wanted = expected_outcome(action, providers, states, switch)
        context = (seed, case, action, providers, switch, states)
        assert (answered or error) == wanted, context
        assert len(net.sent) == len(set(net.sent)), context  # no key tried twice


async def test_no_key_and_no_query_reaches_the_address_or_the_logs(net, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    order(monkeypatch, "tinyfish", "keenable")
    net.replies["tinyfish-1"] = httpx.Response(401)
    redis = MemoryRedis()

    await run("search", redis)

    assert not any("tinyfish-" in url for url in net.urls)
    written = caplog.text + str(redis.data) + str([r.__dict__ for r in caplog.records])
    assert "tinyfish-1" not in written and "keenable-1" not in written


async def test_the_new_providers_have_their_own_limits_not_olosteps():
    tinyfish = web_provider_limits("tinyfish")
    keenable = web_provider_limits("keenable")

    assert (tinyfish.min_interval_ms, tinyfish.max_calls_per_minute) == (300, 30)
    assert (keenable.min_interval_ms, keenable.max_calls_per_minute) == (100, 0)
    assert tinyfish.max_in_flight == keenable.max_in_flight == 0


async def test_a_read_with_no_reader_configured_is_reported(net, monkeypatch):
    order(monkeypatch, "tavily")
    web = web_access.open_web(None, WebCallBudget(1))
    assert web is not None

    with pytest.raises(WebUnavailable, match="no_usable_key"):
        await web.scrape("https://acme.example/")
    assert net.sent == []
