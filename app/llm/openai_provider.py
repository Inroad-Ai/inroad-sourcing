"""StructuredLLMProvider backed by OpenAI directly.

Same shared behavior as Groq and ModelScope (app/llm/chat_completion_provider.py).
Only models in OPENAI_MODELS run, with max_completion_tokens and reasoning off."""

from __future__ import annotations

from typing import Any

from openai import AsyncOpenAI

from app.core.settings import OPENAI_MODELS, settings
from app.domain.llm import LLMAuthenticationError, LLMCallBudget, LLMProviderError
from app.llm.chat_completion_provider import ChatCompletionProvider

# Pinned so no env override can send the key to another host.
OPENAI_BASE_URL = "https://api.openai.com/v1"


class OpenAIProvider(ChatCompletionProvider):
    name = "openai"

    def __init__(
        self,
        *,
        model: str | None = None,
        client: AsyncOpenAI | None = None,
        max_output_tokens: int | None = None,
        max_input_tokens: int | None = None,
        max_attempts: int | None = None,
        call_budget: LLMCallBudget | None = None,
    ) -> None:
        model = model or settings.openai_model
        # Checked before the client is built, so a retired model never sends a request.
        if model not in OPENAI_MODELS:
            raise LLMProviderError(
                f"OpenAI model is not supported, use one of {sorted(OPENAI_MODELS)}"
            )
        super().__init__(
            provider_name="openai",
            model=model,
            client=client or self._build_client(),
            max_output_tokens=max_output_tokens,
            max_input_tokens=max_input_tokens,
            max_attempts=max_attempts,
            call_budget=call_budget,
        )

    def _output_limit_kwargs(self) -> dict[str, Any]:
        # gpt-6-luna refuses max_tokens; this cap also counts reasoning tokens.
        return {"max_completion_tokens": self._max_output_tokens}

    def _extra_create_kwargs(self) -> dict[str, Any]:
        # Reasoning is on by default: off keeps cost and speed like the old models.
        return {"reasoning_effort": "none"}

    @staticmethod
    def _build_client() -> AsyncOpenAI:
        if not settings.openai_api_key.get_secret_value():
            raise LLMAuthenticationError("OPENAI_API_KEY is not set")
        return AsyncOpenAI(
            api_key=settings.openai_api_key.get_secret_value(),
            base_url=OPENAI_BASE_URL,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,  # tenacity is the only retry layer
        )
