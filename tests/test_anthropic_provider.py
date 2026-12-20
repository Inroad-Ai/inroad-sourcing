"""app/llm/anthropic_provider.py: retry semantics (exact call count for
max_attempts), timeout/429/5xx mapping, truncation never retried,
malformed-JSON retried, structured-response validation, usage metadata
nullability. No test here calls a real Anthropic API - `messages.create`
is monkeypatched on a constructed client's `.messages` attribute."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import anthropic
import httpx2
import pytest
from pydantic import BaseModel

from app.domain.llm import (
    LLMBudgetExceededError,
    LLMCallBudget,
    LLMIncompleteResponseError,
    LLMInvalidResponseError,
    LLMRateLimitError,
)
from app.llm.anthropic_provider import AnthropicProvider

pytestmark = pytest.mark.asyncio


class _Schema(BaseModel):
    name: str


def _request() -> httpx2.Request:
    return httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _response(status: int) -> httpx2.Response:
    return httpx2.Response(status, request=_request())


def _fake_anthropic_response(text: str, *, stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=42, output_tokens=7),
    )


def _provider_with_mock_client(create_mock: AsyncMock) -> AnthropicProvider:
    client = SimpleNamespace(messages=SimpleNamespace(create=create_mock))
    return AnthropicProvider(model="test-model", client=client, max_attempts=3)


async def test_successful_call_returns_validated_result():
    create = AsyncMock(return_value=_fake_anthropic_response('{"name": "Acme"}'))
    provider = _provider_with_mock_client(create)

    result = await provider.generate_structured(
        system_prompt="extract stuff", source_data="Acme is a company.", schema=_Schema
    )

    assert result.value.name == "Acme"
    assert result.provider == "anthropic"
    assert result.model == "test-model"
    assert result.input_tokens == 42
    assert result.output_tokens == 7
    assert create.call_count == 1


async def test_truncation_is_never_retried():
    create = AsyncMock(return_value=_fake_anthropic_response("", stop_reason="max_tokens"))
    provider = _provider_with_mock_client(create)

    with pytest.raises(LLMIncompleteResponseError):
        await provider.generate_structured(
            system_prompt="extract stuff", source_data="text", schema=_Schema
        )

    assert create.call_count == 1


async def test_malformed_json_is_retried_up_to_max_attempts():
    create = AsyncMock(return_value=_fake_anthropic_response("not valid json"))
    provider = _provider_with_mock_client(create)

    with pytest.raises(LLMInvalidResponseError):
        await provider.generate_structured(
            system_prompt="extract stuff", source_data="text", schema=_Schema
        )

    assert create.call_count == 3  # max_attempts=3: exactly 3 calls, never 4, never 2


async def test_transient_failure_retries_then_succeeds():
    create = AsyncMock(
        side_effect=[
            anthropic.APIConnectionError(request=_request()),
            _fake_anthropic_response('{"name": "Acme"}'),
        ]
    )
    provider = _provider_with_mock_client(create)

    result = await provider.generate_structured(
        system_prompt="extract stuff", source_data="text", schema=_Schema
    )

    assert result.value.name == "Acme"
    assert create.call_count == 2


async def test_rate_limit_exhausts_all_attempts_then_raises():
    create = AsyncMock(
        side_effect=anthropic.RateLimitError("rate limited", response=_response(429), body=None)
    )
    provider = _provider_with_mock_client(create)

    with pytest.raises(LLMRateLimitError):
        await provider.generate_structured(
            system_prompt="extract stuff", source_data="text", schema=_Schema
        )

    assert create.call_count == 3


async def test_max_attempts_one_means_exactly_one_call():
    create = AsyncMock(return_value=_fake_anthropic_response("not valid json"))
    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    provider = AnthropicProvider(model="test-model", client=client, max_attempts=1)

    with pytest.raises(LLMInvalidResponseError):
        await provider.generate_structured(
            system_prompt="extract stuff", source_data="text", schema=_Schema
        )

    assert create.call_count == 1


async def test_empty_response_content_is_invalid():
    create = AsyncMock(return_value=_fake_anthropic_response(""))
    provider = _provider_with_mock_client(create)

    with pytest.raises(LLMInvalidResponseError):
        await provider.generate_structured(
            system_prompt="extract stuff", source_data="text", schema=_Schema
        )


async def test_usage_tokens_captured_on_result():
    create = AsyncMock(return_value=_fake_anthropic_response('{"name": "Acme"}'))
    provider = _provider_with_mock_client(create)

    result = await provider.generate_structured(
        system_prompt="extract stuff", source_data="text", schema=_Schema
    )

    assert result.input_tokens == 42
    assert result.output_tokens == 7


async def test_missing_api_key_raises_authentication_error(monkeypatch):
    from app.core.settings import settings
    from app.domain.llm import LLMAuthenticationError

    monkeypatch.setattr(settings, "anthropic_api_key", "")
    with pytest.raises(LLMAuthenticationError):
        AnthropicProvider()


# --- per-run call budget ------------------------------------------------------------------


def _budgeted(create_mock: AsyncMock, budget: LLMCallBudget) -> AnthropicProvider:
    client = SimpleNamespace(messages=SimpleNamespace(create=create_mock))
    return AnthropicProvider(model="test-model", client=client, max_attempts=3, call_budget=budget)


async def test_the_budget_refuses_before_any_request_is_sent():
    create = AsyncMock(return_value=_fake_anthropic_response('{"name": "Acme"}'))
    budget = LLMCallBudget(2)
    provider = _budgeted(create, budget)

    for _ in range(2):
        await provider.generate_structured(system_prompt="x", source_data="y", schema=_Schema)
    with pytest.raises(LLMBudgetExceededError):
        await provider.generate_structured(system_prompt="x", source_data="y", schema=_Schema)

    assert create.call_count == 2
    assert (budget.calls, budget.input_tokens, budget.output_tokens) == (2, 84, 14)


async def test_retries_spend_the_budget_and_stop_at_it():
    create = AsyncMock(return_value=_fake_anthropic_response("not valid json"))
    budget = LLMCallBudget(2)
    provider = _budgeted(create, budget)

    with pytest.raises(LLMBudgetExceededError):
        await provider.generate_structured(system_prompt="x", source_data="y", schema=_Schema)

    assert create.call_count == 2  # max_attempts is 3, the budget allowed 2
    assert budget.calls == 2


async def test_billed_responses_that_fail_validation_are_still_counted_and_logged(caplog):
    create = AsyncMock(
        side_effect=[
            _fake_anthropic_response("x", stop_reason="max_tokens"),
        ]
    )
    budget = LLMCallBudget(5)
    provider = _budgeted(create, budget)
    caplog.set_level("INFO", logger="app.llm.usage")

    with pytest.raises(LLMIncompleteResponseError):
        await provider.generate_structured(system_prompt="x", source_data="y", schema=_Schema)

    assert (budget.input_tokens, budget.output_tokens) == (42, 7)
    assert any(record.getMessage() == "llm.call" for record in caplog.records)


async def test_a_budget_must_allow_at_least_one_call():
    with pytest.raises(ValueError):
        LLMCallBudget(0)


async def test_only_a_429_is_refunded():
    from app.domain.llm import refused_unbilled

    class Refused(Exception):
        status_code = 429

    class Failed(Exception):
        status_code = 500

    assert refused_unbilled(Refused()) and not refused_unbilled(Failed())
    budget = LLMCallBudget(1)
    budget.reserve()
    budget.refund()
    budget.refund()
    assert budget.calls == 0
