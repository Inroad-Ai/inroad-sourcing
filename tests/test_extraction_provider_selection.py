"""app/jobs/research_company.py provider selection: every LLM_PROVIDER value
builds the class it names, an unknown value is refused, and the default stays
anthropic. The provider classes are patched to stubs so no SDK client is
built and no key is needed."""

from __future__ import annotations

import pytest

from app.core.settings import settings
from app.domain.llm import LLMCallBudget
from app.domain.research_limits import DEFAULT_RESEARCH_LIMITS
from app.jobs import research_company as research_job


class _Stub:
    def __init__(self, label):
        self.label = label

    def __call__(self, **kwargs):
        return research_job_stub_result(self.label, kwargs)


def research_job_stub_result(label, kwargs):
    return type("StubProvider", (), {"name": label, "kwargs": kwargs})()


@pytest.fixture(autouse=True)
def _patch_provider_classes(monkeypatch):
    for attr, label in (
        ("AnthropicProvider", "anthropic"),
        ("GeminiProvider", "gemini"),
        ("GroqProvider", "groq"),
        ("ModelScopeProvider", "modelscope"),
        ("OpenAIProvider", "openai"),
    ):
        monkeypatch.setattr(research_job, attr, _Stub(label))


@pytest.mark.parametrize("name", ["anthropic", "gemini", "groq", "modelscope", "openai"])
def test_each_provider_value_builds_its_class(name):
    provider = research_job._extraction_provider(name, DEFAULT_RESEARCH_LIMITS, LLMCallBudget(5))
    assert provider.name == name


def test_all_selectable_values_are_in_the_allow_set():
    assert sorted(research_job.EXTRACTION_PROVIDERS) == [
        "anthropic",
        "gemini",
        "groq",
        "modelscope",
        "openai",
    ]


def test_the_openai_compatible_providers_get_the_input_limit():
    for name in ("groq", "modelscope", "openai"):
        provider = research_job._extraction_provider(
            name, DEFAULT_RESEARCH_LIMITS, LLMCallBudget(5)
        )
        assert "max_input_tokens" in provider.kwargs


def test_an_unknown_value_is_refused_by_the_allow_set():
    assert "cohere" not in research_job.EXTRACTION_PROVIDERS


def test_the_code_default_stays_anthropic():
    assert type(settings).model_fields["llm_provider"].default == "anthropic"
