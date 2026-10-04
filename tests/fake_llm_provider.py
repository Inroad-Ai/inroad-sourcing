"""Deterministic fake StructuredLLMProvider for tests - no real network,
no `anthropic` SDK call, matches app.domain.llm.StructuredLLMProvider's
Protocol exactly. No test in this codebase should need a real LLM API."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import BaseModel

from app.domain.llm import LLMError, LLMStructuredResult


@dataclass
class FakeStructuredLLMProvider:
    """By default, returns an empty instance of whatever schema is asked
    for (every extractor schema defaults its list fields to []), so a test
    that doesn't care about extraction behavior gets a harmless "no facts
    found" result. Pass `responses` to script specific
    (schema_name -> BaseModel instance) returns, or `error` to make every
    call raise it (for provider-failure tests), or a custom `handler` for
    anything more dynamic (e.g. per-call-count behavior for retry tests)."""

    responses: dict[str, BaseModel] = field(default_factory=dict)
    error: LLMError | None = None
    handler: Callable[[str, str, type[BaseModel]], BaseModel] | None = None
    provider_name: str = "fake"
    model_name: str = "fake-model"
    calls: list[tuple[str, str, type[BaseModel]]] = field(default_factory=list)

    async def generate_structured(
        self, *, system_prompt: str, source_data: str, schema: type[BaseModel]
    ) -> LLMStructuredResult:
        self.calls.append((system_prompt, source_data, schema))
        if self.error is not None:
            raise self.error
        if self.handler is not None:
            value = self.handler(system_prompt, source_data, schema)
        elif schema.__name__ in self.responses:
            value = self.responses[schema.__name__]
        else:
            value = schema()
        return LLMStructuredResult(
            value=value,
            provider=self.provider_name,
            model=self.model_name,
            input_tokens=10,
            output_tokens=10,
            latency_ms=1,
        )
