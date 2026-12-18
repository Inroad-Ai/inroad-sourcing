"""Pure contract for sourcing's own structured-LLM boundary. No SDK types
(no `anthropic.*`) leak into this module - a concrete provider
(app/llm/anthropic_provider.py, app/llm/gemini_provider.py) implements this Protocol and is the only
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


class LLMBudgetExceededError(LLMError):
    """The run's call budget is spent. Never retried, and raised before any
    request is sent, so it costs nothing."""

    code = "llm_budget_exceeded"


class LLMProviderError(LLMError):
    """The provider refused the request or could not be reached, for a
    reason that is neither auth, rate limit nor timeout."""

    code = "llm_provider_error"


class LLMInputTooLargeError(LLMProviderError):
    """The request would exceed the per-request input limit. Refused before
    sending: never retried, never billed."""

    code = "llm_input_too_large"


class LLMBlockedResponseError(LLMError):
    """The provider blocked the prompt or the answer (safety, recitation...).
    Never retried - the same request gets the same verdict."""

    code = "llm_blocked_response"


class LLMCallBudget:
    """A per-run ceiling on billable model requests, every retry included.
    With each request's output bounded by max_tokens and its input by the
    extraction chunk size, `max_calls` bounds the run's cost.

    One instance per run, shared by every task; asyncio runs them on one
    thread, so the counters need no lock."""

    def __init__(self, max_calls: int) -> None:
        if max_calls < 1:
            raise ValueError("max_calls must be positive")
        self.max_calls = max_calls
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.stopped_reason: str | None = None

    def reserve(self) -> None:
        if self.stopped_reason is not None:
            raise LLMBudgetExceededError(f"run LLM budget stopped: {self.stopped_reason}")
        if self.calls >= self.max_calls:
            raise LLMBudgetExceededError(f"run LLM call budget of {self.max_calls} spent")
        self.calls += 1

    def stop(self, reason: str) -> None:
        """No further calls this run - e.g. a response came back over a
        per-request token limit, so the run's cost bound no longer holds."""
        if self.stopped_reason is None:
            self.stopped_reason = reason

    def refund(self) -> None:
        """Gives back a reserved call the provider refused unbilled (a 429),
        so a rate-limited retry does not use up a later step's share."""
        if self.calls > 0:
            self.calls -= 1

    def record(self, input_tokens: int | None, output_tokens: int | None) -> None:
        self.input_tokens += input_tokens or 0
        self.output_tokens += output_tokens or 0


def refused_unbilled(exc: BaseException) -> bool:
    """A 429: the provider turned the request away before running it."""
    return 429 in (getattr(exc, "status_code", None), getattr(exc, "code", None))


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
