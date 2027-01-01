"""The primer's own call budget: one bad answer is asked for again, once."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import types

from app.domain.llm import LLMError
from app.llm.gemini_provider import GeminiProvider
from app.pipelines.industry_explore.core.policy import DEFAULT_POLICY
from app.pipelines.industry_explore.core.steps import model_steps
from app.pipelines.industry_explore.schemas.answers import PrimerAnswer
from app.pipelines.industry_explore.shared.model_calls import ModelStep

GOOD = {
    "sections": [
        {"heading": "Why it matters", "sentences": [{"text": "Food is grown.", "sources": [1]}]}
    ]
}
# A list where the answer should be an object: not the shape that was asked for.
WRONG_SHAPE = GOOD["sections"]


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.llm.gemini_provider._wait_before_retry", lambda _: 0.0)


def _reply(answer: object) -> types.GenerateContentResponse:
    content = types.Content(role="model", parts=[types.Part(text=json.dumps(answer))])
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=content, finish_reason=types.FinishReason.STOP)]
    )


def _primer_step(*answers: object) -> tuple[ModelStep, AsyncMock]:
    """The real step with its real budget, over a Gemini that gives `answers`."""
    generate = AsyncMock(side_effect=[_reply(a) for a in answers])
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
    _, _, step = model_steps(DEFAULT_POLICY)
    step.llm = GeminiProvider(
        model="test-gemini-model",
        client=client,
        call_budget=step.budget,
        max_input_tokens=DEFAULT_POLICY.primer_max_input_bytes,
        max_output_tokens=DEFAULT_POLICY.primer_max_output_tokens,
    )
    return step, generate


async def _ask(step: ModelStep) -> PrimerAnswer:
    return await step.ask(system_prompt="Write.", source_data="[1] Acme", schema=PrimerAnswer)


async def test_an_answer_in_the_wrong_shape_is_asked_for_again() -> None:
    step, generate = _primer_step(WRONG_SHAPE, GOOD)
    answer = await _ask(step)
    assert answer.sections[0].heading == "Why it matters"
    assert generate.await_count == 2


async def test_a_good_first_answer_costs_one_call() -> None:
    step, generate = _primer_step(GOOD)
    await _ask(step)
    assert generate.await_count == 1


async def test_it_never_asks_more_than_twice() -> None:
    step, generate = _primer_step(WRONG_SHAPE, WRONG_SHAPE, GOOD)
    with pytest.raises(LLMError):
        await _ask(step)
    assert generate.await_count == 2
