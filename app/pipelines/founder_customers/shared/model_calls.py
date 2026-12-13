"""One model call, the way every reading step makes it: how much data fits,
and one wait when the provider says "too many requests"."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

from pydantic import BaseModel

from app.domain.llm import LLMRateLimitError, StructuredLLMProvider

logger = logging.getLogger(__name__)
Answer = TypeVar("Answer", bound=BaseModel)

# Room the provider adds around source_data (schema, roles, wrapping).
PROMPT_MARGIN_BYTES = 800


def data_room(system_prompt: str, schema: type[BaseModel], *, max_input: int) -> int:
    """Bytes left for source_data. Providers count a request's bytes as its
    highest possible token count, so the limit is in bytes."""
    schema_bytes = len(json.dumps(schema.model_json_schema()).encode())
    return max_input - len(system_prompt.encode()) - schema_bytes - PROMPT_MARGIN_BYTES


async def ask(
    llm: StructuredLLMProvider,
    *,
    system_prompt: str,
    source_data: str,
    schema: type[Answer],
    rate_limit_wait: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Answer:
    """Raises LLMError. A rate limit is waited out once, then given up."""
    try:
        answer = await llm.generate_structured(
            system_prompt=system_prompt, source_data=source_data, schema=schema
        )
    except LLMRateLimitError:
        logger.info("customer_search.model_rate_limited_waiting")
        await sleep(rate_limit_wait)
        answer = await llm.generate_structured(
            system_prompt=system_prompt, source_data=source_data, schema=schema
        )
    return schema.model_validate(answer.value.model_dump())
