"""LLM failover and the shared Olostep gate (breaker + daily cap), offline."""

from __future__ import annotations

import httpx
import pytest
from pydantic import BaseModel

from app.core.olostep_gate import OlostepGate
from app.domain.llm import (
    LLMBlockedResponseError,
    LLMInputTooLargeError,
    LLMProviderError,
    LLMRateLimitError,
)
from app.domain.olostep import OlostepCallBudget, OlostepUnavailable
from app.llm.failover_provider import FailoverProvider
from tests.fake_llm_provider import FakeStructuredLLMProvider
from tests.test_olostep import Api, scrape_reply

pytestmark = pytest.mark.asyncio


class Out(BaseModel):
    pass


async def ask(provider):
    return await provider.generate_structured(system_prompt="s", source_data="d", schema=Out)


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def pair(primary_error=None):
    primary = FakeStructuredLLMProvider(error=primary_error, provider_name="gemini")
    fallback = FakeStructuredLLMProvider(provider_name="groq")
    clock = Clock()
    return primary, fallback, clock, FailoverProvider(primary, fallback, clock=clock)


async def test_healthy_primary_is_used_alone():
    primary, fallback, _, provider = pair()
    result = await ask(provider)
    assert result.provider == "gemini"
    assert fallback.calls == []


async def test_rate_limited_primary_falls_back_then_is_skipped_for_the_cooldown():
    primary, fallback, clock, provider = pair(LLMRateLimitError("429"))
    assert (await ask(provider)).provider == "groq"
    assert (await ask(provider)).provider == "groq"
    assert len(primary.calls) == 1  # not asked again while cooling down
    clock.now = 61.0
    await ask(provider)
    assert len(primary.calls) == 2  # tried again after the cooldown


@pytest.mark.parametrize("error", [LLMBlockedResponseError("x"), LLMInputTooLargeError("x")])
async def test_errors_that_are_not_an_outage_do_not_fail_over(error):
    _, fallback, _, provider = pair(error)
    with pytest.raises(type(error)):
        await ask(provider)
    assert fallback.calls == []


async def test_both_down_raises_the_fallbacks_error():
    primary = FakeStructuredLLMProvider(error=LLMRateLimitError("a"))
    fallback = FakeStructuredLLMProvider(error=LLMProviderError("b"))
    with pytest.raises(LLMProviderError):
        await ask(FailoverProvider(primary, fallback))


# --- the gate ------------------------------------------------------------


class MemoryRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def exists(self, key):
        return int(key in self.data)

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def incr(self, key):
        self.data[key] = str(int(self.data.get(key, 0)) + 1)
        return int(self.data[key])

    async def expire(self, key, seconds):
        return True

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)


async def test_breaker_opens_after_consecutive_failures_and_refuses_fast():
    redis = MemoryRedis()
    api = Api(*[httpx.Response(504)] * 3)
    client = api.client(OlostepCallBudget(10), gate=OlostepGate(redis, threshold=3))
    for _ in range(3):
        with pytest.raises(OlostepUnavailable):
            await client.scrape("https://acme.com/")
    sent = len(api.requests)
    with pytest.raises(OlostepUnavailable, match="breaker_open"):
        await client.scrape("https://acme.com/")
    assert len(api.requests) == sent  # nothing was sent
    await client.aclose()


async def test_one_probe_after_cooldown_and_success_closes_it():
    redis = MemoryRedis()
    gate = OlostepGate(redis, threshold=1)
    await gate.record_failure()
    redis.data.pop("olostep:breaker:open")  # the cooldown ended
    api = Api(scrape_reply("# Acme"))
    client = api.client(OlostepCallBudget(10), gate=gate)
    assert await client.scrape("https://acme.com/") == "# Acme"
    assert "olostep:breaker:fails" not in redis.data
    await client.aclose()


async def test_only_one_caller_probes():
    redis = MemoryRedis()
    gate = OlostepGate(redis, threshold=1)
    await gate.record_failure()
    redis.data.pop("olostep:breaker:open")
    await gate.before_call()  # the probe
    with pytest.raises(Exception, match="breaker_open"):
        await gate.before_call()


async def test_daily_cap_refuses_after_the_limit():
    gate = OlostepGate(MemoryRedis(), max_calls_per_day=2)
    await gate.before_call()
    await gate.before_call()
    with pytest.raises(Exception, match="daily_cap"):
        await gate.before_call()


async def test_redis_failure_never_blocks_a_call():
    class Broken:
        def __getattr__(self, name):
            async def boom(*a, **k):
                raise ConnectionError

            return boom

    await OlostepGate(Broken(), max_calls_per_day=1).before_call()


async def test_out_of_credits_leaves_the_breaker_closed():
    # A spent key says nothing about Olostep: the pool sets that key aside and
    # moves on (tests/test_web_access.py), other keys and callers keep working.
    redis = MemoryRedis()
    api = Api(httpx.Response(402), scrape_reply("# Acme"))
    client = api.client(OlostepCallBudget(10), gate=OlostepGate(redis, threshold=3))
    with pytest.raises(OlostepUnavailable, match="http_402"):
        await client.scrape("https://acme.com/")
    assert await client.scrape("https://acme.com/") == "# Acme"
    assert len(api.requests) == 2
    await client.aclose()


class Pace:
    """Stands in for the shared Redis pacer."""

    def __init__(self) -> None:
        self.acquired = 0
        self.cooled = 0

    async def acquire(self, *, remaining_seconds: float) -> None:
        self.acquired += 1

    async def cooldown(self) -> None:
        self.cooled += 1


async def test_every_olostep_call_waits_its_turn_and_a_rate_limit_slows_everyone():
    # One account's rate limit is shared by every search, people and customer search.
    pace = Pace()
    gate = OlostepGate(MemoryRedis(), pace=pace)
    api = Api(httpx.Response(429), scrape_reply("# Acme"))
    client = api.client(OlostepCallBudget(10), gate=gate)

    assert await client.scrape("https://acme.com/") == "# Acme"
    await client.aclose()

    assert pace.acquired == 2 and pace.cooled == 1


class SlowApi(Api):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raise httpx.ReadTimeout("slow page", request=request)


async def test_slow_pages_do_not_open_the_breaker_for_everyone():
    # A page that takes Olostep too long is not an outage; searches must keep working.
    redis = MemoryRedis()
    gate = OlostepGate(redis, threshold=3)
    for _ in range(3):
        client = SlowApi().client(OlostepCallBudget(10), gate=gate)
        with pytest.raises(OlostepUnavailable):
            await client.scrape("https://slow.example/")
        await client.aclose()

    await gate.before_call()  # not refused
    assert "olostep:breaker:open" not in redis.data
