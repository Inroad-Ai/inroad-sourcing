"""Builds the provider LLM_PROVIDER selects, for features that take the
global model settings as they are. Company research keeps its own builder in
app/jobs/research_company.py because its limits come per run."""

from __future__ import annotations

from app.core.settings import settings
from app.domain.llm import LLMCallBudget, StructuredLLMProvider
from app.llm.anthropic_provider import AnthropicProvider
from app.llm.gemini_provider import GeminiProvider
from app.llm.groq_provider import GroqProvider
from app.llm.modelscope_provider import ModelScopeProvider
from app.llm.openai_provider import OpenAIProvider

_CHAT_PROVIDERS = {
    "gemini": GeminiProvider,
    "groq": GroqProvider,
    "modelscope": ModelScopeProvider,
    "openai": OpenAIProvider,
}


def structured_provider(
    budget: LLMCallBudget,
    *,
    max_input_tokens: int | None = None,
    max_output_tokens: int | None = None,
) -> StructuredLLMProvider:
    """Raises an LLMError when the selected provider has no key or model. The
    limits default to the global settings; a feature that puts much into one
    call passes its own."""
    max_output = max_output_tokens or settings.llm_max_output_tokens
    provider_class = _CHAT_PROVIDERS.get(settings.llm_provider)
    if provider_class is None:
        return AnthropicProvider(max_output_tokens=max_output, call_budget=budget)
    return provider_class(
        max_output_tokens=max_output,
        max_input_tokens=max_input_tokens or settings.llm_max_input_tokens,
        call_budget=budget,
    )
