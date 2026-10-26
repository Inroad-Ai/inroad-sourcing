"""StructuredLLMProvider backed by ModelScope's OpenAI-compatible
API-Inference endpoint.

ModelScope speaks the OpenAI API, so this goes through the one `openai` SDK
with ModelScope's base_url. All the shared behavior lives in
app/llm/chat_completion_provider.py; this adds only the reasoning toggle, so
a thinking model does not spend the output budget on reasoning tokens."""

from __future__ import annotations

from typing import Any

from openai import AsyncOpenAI

from app.core.settings import settings
from app.domain.llm import LLMAuthenticationError, LLMCallBudget, LLMProviderError
from app.llm.chat_completion_provider import ChatCompletionProvider


class ModelScopeProvider(ChatCompletionProvider):
    name = "modelscope"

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
        resolved = model or settings.modelscope_model
        if not resolved:
            # No default on purpose: name a model your key can use.
            raise LLMProviderError("MODELSCOPE_MODEL is not set")
        super().__init__(
            provider_name="modelscope",
            model=resolved,
            client=client or self._build_client(),
            max_output_tokens=max_output_tokens,
            max_input_tokens=max_input_tokens,
            max_attempts=max_attempts,
            call_budget=call_budget,
        )

    @staticmethod
    def _build_client() -> AsyncOpenAI:
        if not settings.modelscope_api_key.get_secret_value():
            raise LLMAuthenticationError("MODELSCOPE_API_KEY is not set")
        return AsyncOpenAI(
            api_key=settings.modelscope_api_key.get_secret_value(),
            base_url=settings.modelscope_base_url,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,  # tenacity is the only retry layer
        )

    def _extra_create_kwargs(self) -> dict[str, Any]:
        # Keep reasoning tokens from eating the output budget.
        return {"extra_body": {"enable_thinking": False}}

    def _extra_usage_fields(self) -> dict[str, Any]:
        return {"thinking_disabled": True}
