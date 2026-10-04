"""Pure contract for sourcing's own structured-LLM boundary. No SDK types
(no `anthropic.*`) leak into this module - a concrete provider
(app/llm/anthropic_provider.py) implements this Protocol and is the only
place that imports an LLM SDK. Every extractor calls generate_structured,
never a provider SDK directly - same discipline inroad-api's
BaseLLMProvider enforces, reimplemented here independently (no runtime
import from inroad-api; the two services share an architectural idea, not
code).

Deliberate departure from inroad-api's single-prompt-string interface:
system_prompt (trusted instructions) and source_data (untrusted, crawled
website content) are two distinct parameters, never concatenated by caller
code. The concrete provider is responsible for placing them into the
underlying SDK's actual system/user role separation. This makes "untrusted
content never enters the system role" a structural property of the call
signature, not a convention someone could violate by string-formatting a
prompt a different way next PR."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeVar

from pydantic import BaseModel

SchemaT = TypeVar("SchemaT", bound=BaseModel)


class LLMError(Exception):
    """Base for every provider failure. Callers that don't care which kind
    catch this one."""

    code = "llm_failed"

    def __init__(self, message: str, *, attempts: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.attempts = attempts


class LLMAuthenticationError(LLMError):
    code = "llm_authentication_failed"


class LLMRateLimitError(LLMError):
    code = "llm_rate_limited"


class LLMTimeoutError(LLMError):
    code = "llm_timeout"


class LLMIncompleteResponseError(LLMError):
    """The model stopped because it hit the output-token ceiling. Never
    retried - resending the identical request just re-hits the same
    ceiling (see app/llm/anthropic_provider.py)."""

    code = "llm_incomplete_response"


class LLMInvalidResponseError(LLMError):
    """Output that isn't the JSON the schema asked for. Retried - a fresh
    sample is worth trying."""

    code = "llm_invalid_response"


@dataclass(frozen=True)
class LLMStructuredResult:
    value: BaseModel
    provider: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int


class StructuredLLMProvider(Protocol):
    async def generate_structured(
        self, *, system_prompt: str, source_data: str, schema: type[SchemaT]
    ) -> LLMStructuredResult:
        """Return a validated instance of `schema` plus call metadata.
        Raises an LLMError subclass if the provider fails, truncates, or
        never returns output matching the schema. `source_data` is
        untrusted website content - implementations must place it only in
        a non-system role of the underlying request, never merge it into
        `system_prompt`."""
        ...
