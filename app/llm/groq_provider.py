"""StructuredLLMProvider backed by Groq's OpenAI-compatible endpoint.

Groq exposes an OpenAI-compatible API, so this goes through the one `openai`
SDK with Groq's base_url rather than a second SDK. All the shared behavior
(retry, truncation guard, budget, validation, error mapping) lives in
app/llm/chat_completion_provider.py; this only builds the client."""

from __future__ import annotations

from openai import AsyncOpenAI

from app.core.settings import settings
from app.domain.llm import LLMAuthenticationError, LLMCallBudget, LLMProviderError
from app.llm.chat_completion_provider import ChatCompletionProvider

# Pinned so no env override can send the key to another host.
GROQ_BASE_URL = "https://api.groq.com/openai/v1"


class GroqProvider(ChatCompletionProvider):
    name = "groq"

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
        resolved = model or settings.groq_model
        if not resolved:
            # No default on purpose: name a model your key can use.
            raise LLMProviderError("GROQ_MODEL is not set")
        super().__init__(
            provider_name="groq",
            model=resolved,
            client=client or self._build_client(),
            max_output_tokens=max_output_tokens,
            max_input_tokens=max_input_tokens,
            max_attempts=max_attempts,
            call_budget=call_budget,
        )

    @staticmethod
    def _build_client() -> AsyncOpenAI:
        if not settings.groq_api_key.get_secret_value():
            raise LLMAuthenticationError("GROQ_API_KEY is not set")
        return AsyncOpenAI(
            api_key=settings.groq_api_key.get_secret_value(),
            base_url=GROQ_BASE_URL,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,  # tenacity is the only retry layer
        )
