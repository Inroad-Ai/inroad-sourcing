"""Shared flow for the OpenAI-compatible, chat-completions providers
(app/llm/groq_provider.py, app/llm/modelscope_provider.py). Both speak the
same request/response shape and both go through the one `openai` SDK (with a
per-provider base_url), so the retry loop, truncation guard, budget
accounting, schema validation, error mapping and usage logging live here
once. A concrete provider only supplies its SDK client, its name, and - for
ModelScope - one extra request field (the reasoning toggle).

Implements app.domain.llm.StructuredLLMProvider, same contract and the same
rules as app/llm/anthropic_provider.py and app/llm/gemini_provider.py:

- `system_prompt` (trusted) plus the schema instruction go in the system
  message; `source_data` (untrusted website content) goes only in the user
  message. Never concatenated.
- JSON mode (`response_format={"type": "json_object"}`), not strict
  json_schema: the same choice inroad-api measured (strict mode silently
  dropped most fields), inherited here. Pydantic validation enforces shape.
- tenacity is the only retry layer; the SDK's own retries are off
  (max_retries=0 in each _build_client). Invalid JSON, timeouts, connection
  drops, 429 and 5xx are retried; truncation, auth and bad requests are not.
- Truncation (finish_reason == "length") is checked before parsing, because
  a truncated reply can still be valid JSON that no field would reject.

Cost controls, around the one request each attempt sends:

- `call_budget.reserve()` before every request, retries included, so a
  refused call is never sent.
- `max_output_tokens` on every request; `max_input_tokens` checked (as a
  UTF-8 byte upper bound on tokens) before sending, refused over the limit
  without being sent or billed.
- Reported usage is recorded on the budget and, when a response comes back
  over either per-request limit, the run's budget is stopped."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, TypeVar

import openai
from pydantic import BaseModel
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    RetryError,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.domain.extraction import ExtractionPolicy
from app.domain.llm import (
    LLMAuthenticationError,
    LLMCallBudget,
    LLMError,
    LLMIncompleteResponseError,
    LLMInputTooLargeError,
    LLMInvalidResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMStructuredResult,
    LLMTimeoutError,
    refused_unbilled,
)

logger = logging.getLogger(__name__)
usage_logger = logging.getLogger("app.llm.usage")

SchemaT = TypeVar("SchemaT", bound=BaseModel)

_MAX_WAIT_SECONDS = 8.0
# Role and turn markers the request adds around the text; generous.
_PROMPT_OVERHEAD_TOKENS = 64
_FALLBACK_WAIT = wait_exponential(multiplier=0.5, max=_MAX_WAIT_SECONDS)


@dataclass(frozen=True)
class SdkErrorTypes:
    """One SDK's own exception classes. Both providers go through `openai`,
    so the bundle is shared, but keeping it explicit documents which class
    drives which branch of the retry and mapping logic below."""

    base: type[Exception]
    transient: tuple[type[Exception], ...]
    rate_limit: type[Exception]
    timeout: type[Exception]
    connection: type[Exception]
    authentication: tuple[type[Exception], ...]
    bad_request: tuple[type[Exception], ...]


# `openai` is built by Stainless; Groq going through the same SDK raises the
# identically-shaped classes, so one bundle covers both providers.
OPENAI_SDK_ERRORS = SdkErrorTypes(
    base=openai.OpenAIError,
    transient=(
        openai.APIConnectionError,
        openai.APITimeoutError,
        openai.RateLimitError,
        openai.InternalServerError,
    ),
    rate_limit=openai.RateLimitError,
    timeout=openai.APITimeoutError,
    connection=openai.APIConnectionError,
    authentication=(openai.AuthenticationError, openai.PermissionDeniedError),
    bad_request=(openai.BadRequestError, openai.NotFoundError),
)


class ChatCompletionProvider:
    """Base for the OpenAI-compatible providers. Subclasses set `name` and
    pass their SDK client plus provider label through __init__."""

    name = "chat_completion"

    def __init__(
        self,
        *,
        provider_name: str,
        model: str,
        client: Any,
        max_output_tokens: int | None = None,
        max_input_tokens: int | None = None,
        max_attempts: int | None = None,
        call_budget: LLMCallBudget | None = None,
        sdk_errors: SdkErrorTypes = OPENAI_SDK_ERRORS,
    ) -> None:
        from app.core.settings import settings

        self._provider_name = provider_name
        self._model = model
        self._client = client
        self._max_output_tokens = max_output_tokens or settings.llm_max_output_tokens
        self._max_input_tokens = max_input_tokens or settings.llm_max_input_tokens
        self._max_attempts = max_attempts or ExtractionPolicy().max_attempts
        self._budget = call_budget
        self._sdk_errors = sdk_errors

    def _extra_create_kwargs(self) -> dict[str, Any]:
        """Extra request fields only one provider's SDK needs. Empty except
        ModelScope (disables reasoning) and OpenAI (reasoning_effort)."""
        return {}

    def _output_limit_kwargs(self) -> dict[str, Any]:
        """The output cap, under the name this provider accepts. OpenAI
        overrides it: its current models refuse max_tokens."""
        return {"max_tokens": self._max_output_tokens}

    def _extra_usage_fields(self) -> dict[str, Any]:
        """Extra fields only one provider logs. Empty except ModelScope."""
        return {}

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
                wait=self._wait_before_retry,
                retry=retry_if_exception(self._is_retryable),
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
        system_message = (
            f"{system_prompt}\n\nRespond with ONLY a single JSON object matching this "
            f"JSON Schema, no other text:\n{schema.model_json_schema()}"
        )
        user_message = f"DOCUMENT CONTENT:\n{source_data}"
        input_bound = (
            len(system_message.encode()) + len(user_message.encode()) + _PROMPT_OVERHEAD_TOKENS
        )
        if input_bound > self._max_input_tokens:
            # Before reserve(): nothing is sent, nothing is spent.
            raise LLMInputTooLargeError(
                f"request may be up to {input_bound} input tokens, over the "
                f"{self._max_input_tokens} limit"
            )

        if self._budget is not None:
            self._budget.reserve()  # before the request: a refused call is never sent
        started = time.monotonic()
        try:
            completion = await self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": system_message},
                    {"role": "user", "content": user_message},
                ],
                **self._output_limit_kwargs(),
                response_format={"type": "json_object"},
                **self._extra_create_kwargs(),
            )
        except Exception as exc:
            if self._budget is not None and refused_unbilled(exc):
                self._budget.refund()
            # The status, never the message: messages can echo request content.
            usage_logger.warning(
                "llm.call_failed",
                extra={
                    "extra_fields": {
                        "provider": self._provider_name,
                        "model": self._model,
                        "schema": schema.__name__,
                        "latency_ms": int((time.monotonic() - started) * 1000),
                        "error": type(exc).__name__,
                        "status_code": getattr(exc, "status_code", None),
                    }
                },
            )
            raise
        latency_ms = int((time.monotonic() - started) * 1000)

        input_tokens, output_tokens, reasoning_tokens = _usage(completion)
        if self._budget is not None:
            self._budget.record(input_tokens, output_tokens)
        finish_reason = _finish_reason(completion)
        # Logged before any check: a truncated or invalid response is billed
        # all the same.
        usage_logger.info(
            "llm.call",
            extra={
                "extra_fields": {
                    "provider": self._provider_name,
                    "model": self._model,
                    "schema": schema.__name__,
                    "finish_reason": finish_reason,
                    "latency_ms": latency_ms,
                    "max_output_tokens": self._max_output_tokens,
                    "max_input_tokens": self._max_input_tokens,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "reasoning_tokens": reasoning_tokens,
                    **self._extra_usage_fields(),
                }
            },
        )
        self._check_reported_usage(input_tokens, output_tokens)

        # Before parsing: a truncated reply can still be valid JSON that no
        # optional field would reject.
        if finish_reason == "length":
            raise LLMIncompleteResponseError("response truncated at max_output_tokens")

        content = _content(completion)
        if not content:
            raise LLMInvalidResponseError("empty response content")

        try:
            value = schema.model_validate_json(content)
        except Exception as exc:
            raise LLMInvalidResponseError(f"response did not match schema: {exc}") from exc

        return LLMStructuredResult(
            value=value,
            provider=self._provider_name,
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
        )

    def _is_retryable(self, exc: BaseException) -> bool:
        if isinstance(exc, LLMInvalidResponseError):
            return True
        if isinstance(exc, self._sdk_errors.rate_limit):
            # A 429 asking for longer than we would wait is a quota, not a
            # blip: retrying it only spends budget.
            delay = _retry_after_seconds(exc)
            return delay is None or delay <= _MAX_WAIT_SECONDS
        return isinstance(exc, self._sdk_errors.transient)

    def _wait_before_retry(self, retry_state: RetryCallState) -> float:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        delay = _retry_after_seconds(exc) if isinstance(exc, self._sdk_errors.rate_limit) else None
        if delay is not None:
            return min(delay, _MAX_WAIT_SECONDS)
        return float(_FALLBACK_WAIT(retry_state))

    def _check_reported_usage(self, input_tokens: int | None, output_tokens: int | None) -> None:
        over = []
        if input_tokens is not None and input_tokens > self._max_input_tokens:
            over.append(f"input {input_tokens} > {self._max_input_tokens}")
        if output_tokens is not None and output_tokens > self._max_output_tokens:
            over.append(f"output {output_tokens} > {self._max_output_tokens}")
        if not over:
            return
        reason = "reported usage over the per-request limit: " + ", ".join(over)
        logger.warning(
            "llm.usage_limit_exceeded",
            extra={
                "extra_fields": {
                    "provider": self._provider_name,
                    "model": self._model,
                    "over": over,
                }
            },
        )
        if self._budget is not None:
            self._budget.stop(reason)

    def _as_llm_error(self, exc: BaseException | None, attempts: int) -> LLMError:
        errors = self._sdk_errors
        if isinstance(exc, LLMError):
            if exc.attempts is None:
                exc.attempts = attempts
            return exc
        if isinstance(exc, (errors.timeout, TimeoutError)):
            return LLMTimeoutError(f"{self._provider_name} request timed out", attempts=attempts)
        if isinstance(exc, errors.rate_limit):
            return LLMRateLimitError(
                f"{self._provider_name} rate limit or quota", attempts=attempts
            )
        if isinstance(exc, errors.connection):
            return LLMProviderError(f"could not reach {self._provider_name}", attempts=attempts)
        if isinstance(exc, errors.authentication):
            return LLMAuthenticationError(
                f"{self._provider_name} rejected the credential", attempts=attempts
            )
        if isinstance(exc, (errors.base,)):
            # The status, not the message: messages can echo request content.
            status = getattr(exc, "status_code", None)
            return LLMProviderError(
                f"{self._provider_name} rejected the request ({status})", attempts=attempts
            )
        return LLMProviderError(
            f"unexpected {self._provider_name} failure: {type(exc).__name__}", attempts=attempts
        )


def _usage(completion: Any) -> tuple[int | None, int | None, int | None]:
    usage = getattr(completion, "usage", None)
    if usage is None:
        return None, None, None
    input_tokens = getattr(usage, "prompt_tokens", None)
    output_tokens = getattr(usage, "completion_tokens", None)
    details = getattr(usage, "completion_tokens_details", None)
    reasoning_tokens = getattr(details, "reasoning_tokens", None) if details else None
    return input_tokens, output_tokens, reasoning_tokens


def _finish_reason(completion: Any) -> str | None:
    choices = getattr(completion, "choices", None)
    if not choices:
        return None
    return getattr(choices[0], "finish_reason", None)


def _content(completion: Any) -> str | None:
    choices = getattr(completion, "choices", None)
    if not choices:
        return None
    content = getattr(getattr(choices[0], "message", None), "content", None)
    return content.strip() if content and content.strip() else None


def _retry_after_seconds(exc: BaseException | None) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    header = headers.get("retry-after") if headers is not None else None
    if header is None:
        return None
    try:
        return float(header)
    except (TypeError, ValueError):
        return None
