"""Builds the provider LLM_PROVIDER selects, for features that take the
global model settings as they are. Company research keeps its own builder in
app/jobs/research_company.py because its limits come per run."""

from __future__ import annotations

import logging

from app.core.settings import settings
from app.domain.llm import LLMCallBudget, LLMError, StructuredLLMProvider
from app.llm.anthropic_provider import AnthropicProvider
from app.llm.failover_provider import FailoverProvider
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


logger = logging.getLogger(__name__)

# The order other providers are tried in after the selected one.
_PROVIDER_ORDER = ("anthropic", "gemini", "openai", "groq", "modelscope")


def _build(
    name: str,
    budget: LLMCallBudget,
    *,
    max_input_tokens: int | None,
    max_output_tokens: int | None,
) -> StructuredLLMProvider:
    """One provider by name. Raises an LLMError without its key or model."""
    max_output = max_output_tokens or settings.llm_max_output_tokens
    provider_class = _CHAT_PROVIDERS.get(name)
    if provider_class is None:
        return AnthropicProvider(max_output_tokens=max_output, call_budget=budget)
    return provider_class(
        max_output_tokens=max_output,
        max_input_tokens=max_input_tokens or settings.llm_max_input_tokens,
        call_budget=budget,
    )


def structured_provider(
    budget: LLMCallBudget,
    *,
    max_input_tokens: int | None = None,
    max_output_tokens: int | None = None,
) -> StructuredLLMProvider:
    """The provider LLM_PROVIDER selects, backed by every other provider that
    has a key and model set: when the first is rate-limited or down (a 503, a
    dry free-tier key), the call moves to the next instead of failing. All
    share the run's budget, so a fallback never raises the cap. Raises an
    LLMError when the selected provider has no key or model, as before. The
    limits default to the global settings; a feature that puts much into one
    call passes its own."""
    limits = {"max_input_tokens": max_input_tokens, "max_output_tokens": max_output_tokens}
    primary = _build(settings.llm_provider, budget, **limits)
    others = [settings.llm_fallback_provider, *_PROVIDER_ORDER]
    chain: list[StructuredLLMProvider] = []
    seen: set[str] = {settings.llm_provider}
    for name in others:
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            chain.append(_build(name, budget, **limits))
        except LLMError:
            continue  # no key or model for it: not part of the chain
    if not chain:
        return primary
    rest = chain[-1]
    for provider in reversed(chain[:-1]):
        rest = FailoverProvider(provider, rest)
    return FailoverProvider(primary, rest)
