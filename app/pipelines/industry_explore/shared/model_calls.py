"""One model call, the way every step here makes it: data sized in bytes,
one wait when the provider says "too many requests", and the step's own
budget, so the sort step can never spend what the primer needs."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

from pydantic import BaseModel

from app.domain.llm import LLMCallBudget, LLMError, LLMRateLimitError, StructuredLLMProvider
from app.llm.factory import structured_provider

logger = logging.getLogger(__name__)
Answer = TypeVar("Answer", bound=BaseModel)

# Room the provider adds around source_data (schema, roles, wrapping).
PROMPT_MARGIN_BYTES = 800


def data_room(system_prompt: str, schema: type[BaseModel], *, max_input: int) -> int:
    """Bytes left for source_data. Providers count a request's bytes as its
    highest possible token count, so the limit is in bytes."""
    schema_bytes = len(json.dumps(schema.model_json_schema()).encode())
    return max_input - len(system_prompt.encode()) - schema_bytes - PROMPT_MARGIN_BYTES


class ModelStep:
    """The provider LLM_PROVIDER selects, under one step's own call budget.
    `llm` is None when no key or model is set: the step then says so."""

    def __init__(
        self,
        name: str,
        *,
        max_calls: int,
        max_input_bytes: int,
        max_output_tokens: int,
        rate_limit_wait: float,
        llm: StructuredLLMProvider | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.name = name
        self.budget = LLMCallBudget(max_calls)
        self.max_input_bytes = max_input_bytes
        self._wait = rate_limit_wait
        self._sleep = sleep
        self.model: str | None = None
        if llm is None:
            try:
                llm = structured_provider(
                    self.budget,
                    max_input_tokens=max_input_bytes,
                    max_output_tokens=max_output_tokens,
                )
            except LLMError as exc:
                logger.warning(
                    "industry_refresh.llm_unavailable",
                    extra={"extra_fields": {"step": name, "code": type(exc).__name__}},
                )
                llm = None
        self.llm = llm

    @property
    def available(self) -> bool:
        return self.llm is not None

    async def ask(self, *, system_prompt: str, source_data: str, schema: type[Answer]) -> Answer:
        """Raises LLMError. A rate limit is waited out once, then given up."""
        if self.llm is None:
            raise LLMError("no model configured")
        try:
            answer = await self.llm.generate_structured(
                system_prompt=system_prompt, source_data=source_data, schema=schema
            )
        except LLMRateLimitError:
            await self._sleep(self._wait)
            answer = await self.llm.generate_structured(
                system_prompt=system_prompt, source_data=source_data, schema=schema
            )
        self.model = answer.model
        return schema.model_validate(answer.value.model_dump())

    def usage(self) -> dict[str, int]:
        return {
            f"{self.name}_llm_calls": self.budget.calls,
            "llm_input_tokens": self.budget.input_tokens,
            "llm_output_tokens": self.budget.output_tokens,
        }
