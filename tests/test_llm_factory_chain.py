"""structured_provider backs the selected provider with every other one that
has a key and model, in a fixed order."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from app.core.settings import settings
from app.domain.llm import LLMCallBudget
from app.llm import factory
from app.llm.failover_provider import FailoverProvider


def _names(provider: Any) -> list[str]:
    if isinstance(provider, FailoverProvider):
        return [provider.primary_name, *_names(provider._fallback)]
    return [str(provider.name)]


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch):
    def set_keys(selected: str, *, gemini: bool, groq: bool, openai: bool = False) -> None:
        monkeypatch.setattr(settings, "llm_provider", selected)
        monkeypatch.setattr(settings, "llm_fallback_provider", "")
        monkeypatch.setattr(settings, "anthropic_api_key", "")
        monkeypatch.setattr(settings, "gemini_api_key", "g" if gemini else "")
        monkeypatch.setattr(settings, "gemini_model", "gemini-x" if gemini else "")
        monkeypatch.setattr(settings, "groq_api_key", SecretStr("k" if groq else ""))
        monkeypatch.setattr(settings, "groq_model", "groq-x" if groq else "")
        monkeypatch.setattr(settings, "openai_api_key", SecretStr("o" if openai else ""))
        monkeypatch.setattr(settings, "modelscope_api_key", SecretStr(""))
        monkeypatch.setattr(settings, "modelscope_model", "")

    return set_keys


def test_selected_provider_first_then_the_others_with_keys(keys) -> None:
    keys("gemini", gemini=True, groq=True, openai=True)
    provider = factory.structured_provider(LLMCallBudget(10))
    assert _names(provider) == ["gemini", "openai", "groq"]


def test_a_provider_without_a_key_is_left_out(keys) -> None:
    keys("groq", gemini=False, groq=True)
    provider = factory.structured_provider(LLMCallBudget(10))
    assert not isinstance(provider, FailoverProvider)
    assert provider.name == "groq"


def test_the_selected_provider_still_needs_its_own_key(keys) -> None:
    keys("gemini", gemini=False, groq=True)
    with pytest.raises(Exception) as caught:
        factory.structured_provider(LLMCallBudget(10))
    assert "GEMINI" in str(caught.value).upper()
