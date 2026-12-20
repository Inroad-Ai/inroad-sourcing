"""The only module in this service allowed to import the `google-genai` SDK.
Implements app.domain.llm.StructuredLLMProvider, same as
app/llm/anthropic_provider.py, and keeps its rules:

- Prompt-embedded JSON schema + JSON mode (`response_mime_type`) + Pydantic
  validation, not Gemini's schema-constrained generation (`response_schema`):
  the same choice inroad-api's Gemini provider made, for the same untested
  reason. Revisit with a measurement, not a guess.
- tenacity is the only retry layer. The SDK retries nothing unless given
  `retry_options`, which is never set here (a test holds the SDK to that).
- Truncation (MAX_TOKENS) is never retried, and neither is a blocked
  prompt or answer: resending the same request gets the same result.
- `system_prompt` goes into `system_instruction`, `source_data` (untrusted
  website content) into the one user turn. Never concatenated.

Cost controls, all before or around the one request each attempt sends:

- `call_budget.reserve()` before every request, retries included, so a run
  never sends more than its budget. A refused call is never sent.
- `max_output_tokens` on every request. Google documents it as including
  thinking tokens, which are billed as output; a model that runs out while
  thinking stops with MAX_TOKENS, still billed, and that is not retried.
- `max_input_tokens`: the request's UTF-8 size is checked before it is sent
  and refused over the limit. This is an estimate, not a tokenizer count:
  it assumes no token covers less than one byte (true of byte-fallback
  tokenizers; not something Google documents), which makes bytes an upper
  bound on tokens.
- After each response the reported counts are checked against both limits,
  which is what backs both assumptions: a response over either one stops
  the run's budget, so the run makes no further calls."""

from __future__ import annotations

import logging
import re
import time
from typing import Any, TypeVar

import httpx
from google import genai
from google.genai import errors, types
from pydantic import BaseModel
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    RetryError,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.core.settings import settings
from app.domain.extraction import ExtractionPolicy
from app.domain.llm import (
    LLMAuthenticationError,
    LLMBlockedResponseError,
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

# Pinned so GOOGLE_GEMINI_BASE_URL in the environment can't send the key elsewhere.
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/"
_MAX_WAIT_SECONDS = 8.0
# Role and turn markers the request adds around the text; generous.
_PROMPT_OVERHEAD_TOKENS = 64
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_BLOCKING_FINISH_REASONS = frozenset(
    {
        types.FinishReason.SAFETY,
        types.FinishReason.RECITATION,
        types.FinishReason.LANGUAGE,
        types.FinishReason.BLOCKLIST,
        types.FinishReason.PROHIBITED_CONTENT,
        types.FinishReason.SPII,
    }
)
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)s$")


class GeminiProvider:
    name = "gemini"

    def __init__(
        self,
        *,
        model: str | None = None,
        client: genai.Client | Any | None = None,
        max_output_tokens: int | None = None,
        max_input_tokens: int | None = None,
        max_attempts: int | None = None,
        call_budget: LLMCallBudget | None = None,
        thinking_budget: int | None = None,
        thinking_level: str | None = None,
    ) -> None:
        self._model = model or settings.gemini_model
        if not self._model:
            # No default on purpose: name a model you have checked exists.
            raise LLMProviderError("GEMINI_MODEL is not set")
        self._max_output_tokens = max_output_tokens or settings.llm_max_output_tokens
        self._max_input_tokens = max_input_tokens or settings.llm_max_input_tokens
        self._max_attempts = max_attempts or ExtractionPolicy().max_attempts
        self._budget = call_budget
        self._thinking_budget = (
            thinking_budget if thinking_budget is not None else settings.gemini_thinking_budget
        )
        level = thinking_level or settings.gemini_thinking_level
        if level is not None and self._thinking_budget is not None:
            raise LLMProviderError("set GEMINI_THINKING_LEVEL or GEMINI_THINKING_BUDGET, not both")
        self._thinking_level = types.ThinkingLevel[level.upper()] if level else None
        self._client = client or self._build_client()

    @staticmethod
    def _build_client() -> genai.Client:
        if not settings.gemini_api_key:
            raise LLMAuthenticationError("GEMINI_API_KEY is not set")
        return genai.Client(
            api_key=settings.gemini_api_key,
            # Explicit, so GOOGLE_GENAI_USE_VERTEXAI can't switch backends.
            vertexai=False,
            http_options=types.HttpOptions(
                base_url=GEMINI_BASE_URL,
                timeout=int(settings.llm_timeout_seconds * 1000),  # milliseconds
                # retry_options deliberately unset: tenacity is the only retry layer.
            ),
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
                wait=_wait_before_retry,
                retry=retry_if_exception(_is_retryable),
                reraise=True,
            ):
                with attempt:
                    return await _attempt()
        except RetryError as exc:
            raise _as_llm_error(exc.last_attempt.exception(), attempts) from exc
        except Exception as exc:  # noqa: BLE001 - mapped to a typed LLMError below
            raise _as_llm_error(exc, attempts) from exc

        raise AssertionError("unreachable: AsyncRetrying always returns or raises")

    async def _complete_and_validate(
        self, system_prompt: str, source_data: str, schema: type[SchemaT]
    ) -> LLMStructuredResult:
        system_instruction = (
            f"{system_prompt}\n\nRespond with ONLY a single JSON object matching this "
            f"JSON Schema, no other text:\n{schema.model_json_schema()}"
        )
        user_text = f"DOCUMENT CONTENT:\n{source_data}"
        input_bound = (
            len(system_instruction.encode()) + len(user_text.encode()) + _PROMPT_OVERHEAD_TOKENS
        )
        if input_bound > self._max_input_tokens:
            # Before reserve(): nothing is sent, nothing is spent.
            raise LLMInputTooLargeError(
                f"request may be up to {input_bound} input tokens, over the "
                f"{self._max_input_tokens} limit"
            )

        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            max_output_tokens=self._max_output_tokens,
            response_mime_type="application/json",
            candidate_count=1,
            # No tools are passed, but the SDK enables automatic function
            # calling by default; off so it can never make a second request.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=self._thinking_config(),
        )
        contents = [types.Content(role="user", parts=[types.Part(text=user_text)])]

        if self._budget is not None:
            self._budget.reserve()  # before the request: a refused call is never sent
        started = time.monotonic()
        try:
            response = await self._client.aio.models.generate_content(
                model=self._model, contents=contents, config=config
            )
        except Exception as exc:
            # Counted in the budget, except a 429. A timeout may still have
            # been billed; Gemini reports no usage for it.
            if self._budget is not None and refused_unbilled(exc):
                self._budget.refund()
            usage_logger.warning(
                "llm.call_failed",
                extra={
                    "extra_fields": {
                        "provider": "gemini",
                        "model": self._model,
                        "schema": schema.__name__,
                        "latency_ms": int((time.monotonic() - started) * 1000),
                        "error": type(exc).__name__,
                        "status_code": getattr(exc, "code", None),
                        "status": getattr(exc, "status", None),
                    }
                },
            )
            raise
        latency_ms = int((time.monotonic() - started) * 1000)

        usage = _usage(response)
        input_tokens = _sum(usage, "prompt_token_count", "tool_use_prompt_token_count")
        # Thinking tokens are billed as output.
        output_tokens = _sum(usage, "candidates_token_count", "thoughts_token_count")
        if self._budget is not None:
            self._budget.record(input_tokens, output_tokens)
        finish_reason = _finish_reason(response)
        block_reason = _block_reason(response)
        # Logged before any check: a truncated, blocked or invalid response
        # is billed all the same.
        usage_logger.info(
            "llm.call",
            extra={
                "extra_fields": {
                    "provider": "gemini",
                    "model": self._model,
                    "schema": schema.__name__,
                    "finish_reason": finish_reason.name if finish_reason else None,
                    "block_reason": block_reason,
                    "latency_ms": latency_ms,
                    "max_output_tokens": self._max_output_tokens,
                    "max_input_tokens": self._max_input_tokens,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    **usage,
                }
            },
        )
        self._check_reported_usage(input_tokens, output_tokens)

        if block_reason is not None:
            raise LLMBlockedResponseError(f"prompt blocked: {block_reason}")
        if finish_reason == types.FinishReason.MAX_TOKENS:
            raise LLMIncompleteResponseError("response truncated at max_output_tokens")
        if finish_reason in _BLOCKING_FINISH_REASONS:
            raise LLMBlockedResponseError(f"response blocked: {finish_reason.name}")

        content = _content(response)
        if not content:
            raise LLMInvalidResponseError("empty response content")

        try:
            value = schema.model_validate_json(content)
        except Exception as exc:
            raise LLMInvalidResponseError(f"response did not match schema: {exc}") from exc

        return LLMStructuredResult(
            value=value,
            provider="gemini",
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
        )

    def _thinking_config(self) -> types.ThinkingConfig | None:
        if self._thinking_level is not None:
            return types.ThinkingConfig(thinking_level=self._thinking_level)
        if self._thinking_budget is not None:
            return types.ThinkingConfig(thinking_budget=self._thinking_budget)
        return None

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
            extra={"extra_fields": {"provider": "gemini", "model": self._model, "over": over}},
        )
        if self._budget is not None:
            self._budget.stop(reason)


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, LLMInvalidResponseError):
        return True
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, errors.APIError):
        if exc.code not in _RETRYABLE_STATUS_CODES:
            return False
        # A 429 asking for longer than we would wait is a quota, not a blip:
        # retrying it only spends budget.
        delay = _server_retry_delay(exc)
        return delay is None or delay <= _MAX_WAIT_SECONDS
    return False


_FALLBACK_WAIT = wait_exponential(multiplier=0.5, max=_MAX_WAIT_SECONDS)


def _wait_before_retry(retry_state: RetryCallState) -> float:
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    delay = _server_retry_delay(exc) if isinstance(exc, errors.APIError) else None
    if delay is not None:
        return min(delay, _MAX_WAIT_SECONDS)
    return float(_FALLBACK_WAIT(retry_state))


def _server_retry_delay(exc: errors.APIError) -> float | None:
    """The wait a 429 asks for: a Retry-After header, or Google's RetryInfo
    `retryDelay` ("23s") in the error details."""
    headers = getattr(getattr(exc, "response", None), "headers", None)
    retry_after = headers.get("retry-after") if headers is not None else None
    if retry_after is not None:
        try:
            return float(retry_after)
        except (TypeError, ValueError):
            pass
    details = exc.details if isinstance(exc.details, dict) else {}
    error = details.get("error", details)
    for item in error.get("details", []) if isinstance(error, dict) else []:
        if isinstance(item, dict) and str(item.get("@type", "")).endswith("RetryInfo"):
            match = _DURATION.match(str(item.get("retryDelay", "")))
            if match:
                return float(match.group(1))
    return None


def _as_llm_error(exc: BaseException | None, attempts: int) -> LLMError:
    if isinstance(exc, LLMError):
        if exc.attempts is None:
            exc.attempts = attempts
        return exc
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return LLMTimeoutError("Gemini request timed out", attempts=attempts)
    if isinstance(exc, httpx.TransportError):
        return LLMProviderError("could not reach Gemini", attempts=attempts)
    if isinstance(exc, errors.APIError):
        if exc.code == 429:
            return LLMRateLimitError(
                f"Gemini rate limit or quota ({exc.status})", attempts=attempts
            )
        if exc.code in (401, 403) or _is_bad_key(exc):
            return LLMAuthenticationError(
                f"Gemini rejected the credential ({exc.code} {exc.status})", attempts=attempts
            )
        # The status, not the message: messages can echo request content.
        return LLMProviderError(
            f"Gemini rejected the request ({exc.code} {exc.status})", attempts=attempts
        )
    return LLMProviderError(f"unexpected Gemini failure: {type(exc).__name__}", attempts=attempts)


def _is_bad_key(exc: errors.APIError) -> bool:
    # Gemini answers a bad key with 400 INVALID_ARGUMENT, reason API_KEY_INVALID.
    return exc.code == 400 and "API_KEY_INVALID" in str(exc.details)


def _usage(response: Any) -> dict[str, int]:
    metadata = getattr(response, "usage_metadata", None)
    if metadata is None:
        return {}
    fields = (
        "prompt_token_count",
        "candidates_token_count",
        "thoughts_token_count",
        "cached_content_token_count",
        "tool_use_prompt_token_count",
        "total_token_count",
    )
    return {
        name: value for name in fields if isinstance(value := getattr(metadata, name, None), int)
    }


def _sum(usage: dict[str, int], *names: str) -> int | None:
    present = [usage[name] for name in names if name in usage]
    return sum(present) if present else None


def _finish_reason(response: Any) -> types.FinishReason | None:
    candidates = getattr(response, "candidates", None)
    if not candidates:
        return None
    return getattr(candidates[0], "finish_reason", None)


def _block_reason(response: Any) -> str | None:
    feedback = getattr(response, "prompt_feedback", None)
    reason = getattr(feedback, "block_reason", None)
    if reason is None:
        return None
    return getattr(reason, "name", str(reason))


def _content(response: Any) -> str | None:
    candidates = getattr(response, "candidates", None)
    if not candidates:
        return None
    content = getattr(candidates[0], "content", None)
    parts = getattr(content, "parts", None) or []
    # Thinking models can put a thought part before the answer.
    texts = [part.text for part in parts if not getattr(part, "thought", None) and part.text]
    return "".join(texts).strip() or None
