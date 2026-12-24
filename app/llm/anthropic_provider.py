"""The only module in this service allowed to import the `anthropic` SDK.
Implements app.domain.llm.StructuredLLMProvider - every extractor calls
generate_structured, never this module's SDK client directly.

Architectural choices borrowed deliberately from inroad-api's
BaseLLMProvider (reimplemented independently here, no runtime import
across repos - see CLAUDE.md's "never a cross-service DB foreign key"
spirit extended to "never a cross-service runtime import" for this PR):

- Prompt-embedded JSON schema + loose JSON mode + Pydantic validation,
  not Anthropic's native strict structured-output mode - inroad-api
  measured strict mode silently dropping most fields on a real
  extraction; this service has not independently re-measured that
  tradeoff and inherits the same choice rather than guessing differently.
- tenacity for retry, with the SDK's own retry disabled (max_retries=0)
  so tenacity is the only retry layer - stacking both silently turns one
  logical attempt into several real HTTP requests.
- Truncation (max_tokens stop reason) is never retried - resending the
  same request just re-hits the same output ceiling.

Departure from inroad-api: `system_prompt` and `source_data` are passed to
generate_structured as separate parameters (see app/domain/llm.py) and are
placed into Anthropic's actual separate `system` parameter and the single
`messages` user turn respectively - never concatenated into one string by
this module or its caller. That is what makes "untrusted website content
never enters the system role" a structural property of this call, not a
prompt-authoring convention."""

from __future__ import annotations

import logging
import time
from typing import TypeVar

import anthropic
from pydantic import BaseModel
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from app.core.settings import settings
from app.domain.extraction import ExtractionPolicy
from app.domain.llm import (
    LLMAuthenticationError,
    LLMBudgetExceededError,
    LLMCallBudget,
    LLMIncompleteResponseError,
    LLMInvalidResponseError,
    LLMRateLimitError,
    LLMStructuredResult,
    LLMTimeoutError,
    refused_unbilled,
)

logger = logging.getLogger(__name__)
usage_logger = logging.getLogger("app.llm.usage")

SchemaT = TypeVar("SchemaT", bound=BaseModel)

_MAX_WAIT_SECONDS = 8.0


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        *,
        model: str | None = None,
        client: anthropic.AsyncAnthropic | None = None,
        max_output_tokens: int | None = None,
        max_attempts: int | None = None,
        call_budget: LLMCallBudget | None = None,
    ) -> None:
        self._model = model or settings.anthropic_model
        self._client = client or self._build_client()
        self._max_output_tokens = max_output_tokens or settings.llm_max_output_tokens
        self._max_attempts = max_attempts or ExtractionPolicy().max_attempts
        self._budget = call_budget

    @staticmethod
    def _build_client() -> anthropic.AsyncAnthropic:
        if not settings.anthropic_api_key:
            raise LLMAuthenticationError("ANTHROPIC_API_KEY is not set")
        return anthropic.AsyncAnthropic(
            api_key=settings.anthropic_api_key,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,  # tenacity is the only retry layer - see module docstring
        )

    async def generate_structured(
        self, *, system_prompt: str, source_data: str, schema: type[SchemaT]
    ) -> LLMStructuredResult:
        attempts = 0

        async def _attempt() -> LLMStructuredResult:
            nonlocal attempts
            attempts += 1
            return await self._complete_and_validate(system_prompt, source_data, schema)

        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self._max_attempts),
                wait=wait_exponential(multiplier=0.5, max=_MAX_WAIT_SECONDS),
                retry=retry_if_exception_type(
                    (
                        anthropic.APIConnectionError,
                        anthropic.APITimeoutError,
                        anthropic.RateLimitError,
                        anthropic.InternalServerError,
                        LLMInvalidResponseError,
                    )
                ),
                reraise=True,
            ):
                with attempt:
                    return await _attempt()
        except RetryError as exc:
            raise self._as_llm_error(exc.last_attempt.exception(), attempts) from exc
        except Exception as exc:  # noqa: BLE001 - mapped to a typed LLMError below
            raise self._as_llm_error(exc, attempts) from exc

        raise AssertionError("unreachable: AsyncRetrying always returns or raises")

    async def _complete_and_validate(
        self, system_prompt: str, source_data: str, schema: type[SchemaT]
    ) -> LLMStructuredResult:
        schema_instruction = (
            f"{system_prompt}\n\nRespond with ONLY a single JSON object matching this "
            f"JSON Schema, no other text:\n{schema.model_json_schema()}"
        )
        if self._budget is not None:
            self._budget.reserve()  # before the request: a refused call is never billed
        started = time.monotonic()
        try:
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=self._max_output_tokens,
                system=schema_instruction,
                messages=[{"role": "user", "content": f"DOCUMENT CONTENT:\n{source_data}"}],
            )
        except Exception as exc:
            if self._budget is not None and refused_unbilled(exc):
                self._budget.refund()
            raise
        latency_ms = int((time.monotonic() - started) * 1000)
        input_tokens = getattr(response.usage, "input_tokens", None)
        output_tokens = getattr(response.usage, "output_tokens", None)
        if self._budget is not None:
            self._budget.record(input_tokens, output_tokens)
        # Logged before any check: a truncated or invalid response is billed
        # all the same.
        usage_logger.info(
            "llm.call",
            extra={
                "extra_fields": {
                    "provider": "anthropic",
                    "model": self._model,
                    "schema": schema.__name__,
                    "stop_reason": response.stop_reason,
                    "latency_ms": latency_ms,
                    "max_output_tokens": self._max_output_tokens,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                }
            },
        )

        if response.stop_reason == "max_tokens":
            raise LLMIncompleteResponseError("response truncated at max_output_tokens")

        text_blocks = [block.text for block in response.content if block.type == "text"]
        content = "".join(text_blocks).strip()
        if not content:
            raise LLMInvalidResponseError("empty response content")

        try:
            value = schema.model_validate_json(content)
        except Exception as exc:
            raise LLMInvalidResponseError(f"response did not match schema: {exc}") from exc

        return LLMStructuredResult(
            value=value,
            provider="anthropic",
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
        )

    @staticmethod
    def _as_llm_error(exc: BaseException | None, attempts: int) -> Exception:
        if isinstance(exc, anthropic.AuthenticationError):
            return LLMAuthenticationError(str(exc), attempts=attempts)
        if isinstance(exc, anthropic.RateLimitError):
            return LLMRateLimitError(str(exc), attempts=attempts)
        if isinstance(exc, (anthropic.APITimeoutError, TimeoutError)):
            return LLMTimeoutError(str(exc), attempts=attempts)
        if isinstance(
            exc, (LLMIncompleteResponseError, LLMInvalidResponseError, LLMBudgetExceededError)
        ):
            return exc
        if isinstance(exc, (anthropic.APIConnectionError, anthropic.InternalServerError)):
            return LLMInvalidResponseError(str(exc), attempts=attempts)
        return LLMInvalidResponseError(f"unexpected provider failure: {exc}", attempts=attempts)
