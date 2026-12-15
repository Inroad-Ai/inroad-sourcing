"""StructuredLLMProvider backed by OpenAI directly.

Same shared behavior as Groq and ModelScope (app/llm/chat_completion_provider.py);
this only builds the client. The model must accept max_tokens, so not an
o-series reasoning model."""

from __future__ import annotations

from openai import AsyncOpenAI

from app.core.settings import settings
from app.domain.llm import LLMAuthenticationError, LLMCallBudget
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
        super().__init__(
            provider_name="openai",
            model=model or settings.openai_model,
            client=client or self._build_client(),
            max_output_tokens=max_output_tokens,
            max_input_tokens=max_input_tokens,
            max_attempts=max_attempts,
            call_budget=call_budget,
        )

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
