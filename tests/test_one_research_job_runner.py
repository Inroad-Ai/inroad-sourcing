"""scripts/run_one_research_job.py: the isolation checks it refuses to run
without, the worker it builds (inspected, never started), and the ceilings
the job runs under. Nothing here connects to Redis or crawls."""

from __future__ import annotations

import argparse
import uuid
from dataclasses import replace

import pytest

from app.domain.research_limits import DEFAULT_RESEARCH_LIMITS, ResearchLimits
from app.domain.research_outcomes import RESEARCH_JOB_NAME, research_job_id
from app.extraction.schemas import CompanyProfileExtraction
from app.jobs import research_company as research_job
from app.services.company_research import CompanyResearchService
from scripts import run_one_research_job as runner
from tests.test_research_company_job import _fake_research_result, _patch_session_factory

pytestmark = pytest.mark.asyncio

RUN_ID = uuid.uuid4()
# Approximate list prices used only to state the bound; check before relying on them.
USD_PER_INPUT_TOKEN = 1 / 1_000_000
USD_PER_OUTPUT_TOKEN = 5 / 1_000_000
WORST_INPUT_TOKENS_PER_CALL = 2_225


def _args(**overrides) -> argparse.Namespace:
    values = {
        "database": "inroad_sourcing_live_1",
        "queue": "arq:sourcing-live-1",
        "run_id": RUN_ID,
        "domain": "example.com",
        "extraction": "stub",
        "redis_db": 13,
        "allow_www": False,
        "max_llm_calls": None,
        "olostep_max_calls": 0,
        "check": True,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _good_facts() -> runner.Facts:
    return runner.Facts(
        db_host="localhost",
        db_name="inroad_sourcing_live_1",
        db_revision="411a57ffb859",
        head_revision="411a57ffb859",
        runs=[
            {
                "id": str(RUN_ID),
                "domain": "example.com",
                "status": "pending",
                "attempt": 0,
                "caller_service": "inroad-api",
            }
        ],
        flags={"job_ingestion_enabled": False, "people_collection_enabled": False},
        redis_db=13,
        configured_queue="arq:sourcing-live-1",
        queued_job_ids=[research_job_id(RUN_ID, 0)],
    )


async def test_the_intended_setup_passes():
    assert runner.isolation_problems(_good_facts(), _args()) == []


@pytest.mark.parametrize(
    ("facts", "args", "fragment"),
    [
        ({"db_host": "10.0.0.5"}, {}, "not local"),
        ({"db_name": "inroad"}, {"database": "inroad"}, "disposable"),
        ({"db_name": "inroad_sourcing_test"}, {"database": "inroad_sourcing_test"}, "disposable"),
        ({"db_name": "inroad_sourcing_live_2"}, {}, "does not name"),
        ({"db_revision": "796520d6c692"}, {}, "head revision"),
        ({"runs": []}, {}, "exactly 1 research run"),
        ({"runs": [{}, {}]}, {}, "exactly 1 research run"),
        (
            {
                "runs": [
                    {
                        "id": str(RUN_ID),
                        "domain": "example.com",
                        "status": "running",
                        "attempt": 0,
                        "caller_service": "inroad-api",
                    }
                ]
            },
            {},
            "status",
        ),
        (
            {
                "runs": [
                    {
                        "id": str(RUN_ID),
                        "domain": "example.com",
                        "status": "pending",
                        "attempt": 1,
                        "caller_service": "inroad-api",
                    }
                ]
            },
            {},
            "attempt",
        ),
        ({}, {"domain": "127.0.0.1"}, "public research target"),
        ({"nonempty_tables": {"persons": 3}}, {}, "persons"),
        ({"flags": {"job_ingestion_enabled": True}}, {}, "job_ingestion_enabled is enabled"),
        ({"redis_db": 15}, {"redis_db": 15}, "--redis-db must be one of"),
        ({"redis_db": 0}, {"redis_db": 0}, "--redis-db must be one of"),
        ({"redis_db": 14}, {"redis_db": 14}, "--redis-db must be one of"),
        ({"redis_db": 12}, {}, "does not select --redis-db"),
        ({"configured_queue": "arq:sourcing"}, {}, "ARQ_QUEUE_NAME"),
        ({"configured_queue": "arq:sourcing-smoke"}, {"queue": "arq:sourcing-smoke"}, "dedicated"),
        ({"queued_job_ids": []}, {}, "first job"),
        ({"queued_job_ids": [research_job_id(RUN_ID, 0), "other"]}, {}, "first job"),
        ({"worker_listening": True}, {}, "another worker"),
        ({"db13_other_keys": ["arq:queue"]}, {}, "unexpected keys"),
        ({}, {"max_llm_calls": 41}, "--max-llm-calls"),
        ({}, {"max_llm_calls": 0}, "--max-llm-calls"),
        ({"anthropic_key_present": False}, {"extraction": "anthropic"}, "ANTHROPIC_API_KEY"),
        (
            {"gemini_key_present": False, "gemini_model": "m"},
            {"extraction": "gemini"},
            "GEMINI_API_KEY",
        ),
        (
            {"gemini_key_present": True, "gemini_model": ""},
            {"extraction": "gemini"},
            "GEMINI_MODEL",
        ),
    ],
)
async def test_every_unsafe_setup_is_refused(facts, args, fragment):
    problems = runner.isolation_problems(replace(_good_facts(), **facts), _args(**args))
    assert any(fragment in problem for problem in problems), problems


async def test_the_worker_runs_one_research_job_and_nothing_else():
    worker = runner.build_worker("arq:sourcing-live-1", "example.com")

    assert set(worker.functions) == {RESEARCH_JOB_NAME}
    job = worker.functions[RESEARCH_JOB_NAME]
    assert job.coroutine is research_job.research_company
    assert job.max_tries == 1
    assert job.timeout_s == research_job.JOB_TIMEOUT_SECONDS
    assert worker.cron_jobs == []
    assert worker.queue_name == "arq:sourcing-live-1"
    assert worker.burst is True
    assert worker.max_burst_jobs == 1
    # arq sizes its semaphore max_jobs + 1; max_jobs is what caps running jobs.
    assert worker.max_jobs == 1
    assert worker.allow_abort_jobs is False


async def test_the_test_ceilings_and_their_cost_bound():
    limits = runner.TEST_LIMITS
    assert limits.max_calls == 40
    assert limits.extraction.max_total_tasks * limits.extraction.max_attempts == 40
    assert limits.crawl.max_pages == 10 and limits.crawl.max_total_requests == 20
    assert limits.discovery.max_total_requests == 20
    worst = limits.max_calls * (
        WORST_INPUT_TOKENS_PER_CALL * USD_PER_INPUT_TOKEN
        + limits.llm_max_output_tokens * USD_PER_OUTPUT_TOKEN
    )
    assert worst < 0.55
    default_worst = DEFAULT_RESEARCH_LIMITS.max_calls * (
        WORST_INPUT_TOKENS_PER_CALL * USD_PER_INPUT_TOKEN + 4096 * USD_PER_OUTPUT_TOKEN
    )
    assert DEFAULT_RESEARCH_LIMITS.max_calls == 360 and default_worst < 9


async def test_the_stub_provider_makes_no_call_and_returns_an_empty_result():
    result = await runner.StubExtractionProvider().generate_structured(
        system_prompt="x", source_data="y", schema=CompanyProfileExtraction
    )
    assert result.value == CompanyProfileExtraction()
    assert (result.input_tokens, result.output_tokens) == (0, 0)


async def test_the_job_runs_under_the_limits_in_ctx(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    from app.db import research_run as research_run_db

    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="limits", domain="stripe.com"
    )
    seen: dict = {}

    def fake_provider(**kwargs):
        seen["provider"] = kwargs
        return runner.StubExtractionProvider()

    original_init = CompanyResearchService.__init__

    def spy_init(self, **kwargs):
        seen["service"] = kwargs
        original_init(self, **kwargs)

    async def fake_run(self, domain, *, skip_extractors=frozenset()):
        return _fake_research_result(domain)

    monkeypatch.setattr(research_job, "AnthropicProvider", fake_provider)
    monkeypatch.setattr(CompanyResearchService, "__init__", spy_init)
    monkeypatch.setattr(CompanyResearchService, "run", fake_run)

    await research_job.research_company({"research_limits": runner.TEST_LIMITS}, str(run.id))

    assert seen["provider"]["max_output_tokens"] == 2048
    assert seen["provider"]["max_attempts"] == 2
    assert seen["provider"]["call_budget"].max_calls == 40
    assert seen["service"]["extraction_policy"] == runner.TEST_LIMITS.extraction
    assert seen["service"]["crawl_policy"] == runner.TEST_LIMITS.crawl
    assert seen["service"]["discovery_policy"] == runner.TEST_LIMITS.discovery


async def test_a_job_without_limits_in_ctx_uses_the_defaults(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    from app.db import research_run as research_run_db

    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="defaults", domain="stripe.com"
    )
    seen: dict = {}

    def fake_provider(**kwargs):
        seen.update(kwargs)
        return runner.StubExtractionProvider()

    async def fake_run(self, domain, *, skip_extractors=frozenset()):
        return _fake_research_result(domain)

    monkeypatch.setattr(research_job, "AnthropicProvider", fake_provider)
    monkeypatch.setattr(CompanyResearchService, "run", fake_run)

    await research_job.research_company({}, str(run.id))

    assert seen["max_output_tokens"] is None  # settings decide
    assert seen["call_budget"].max_calls == DEFAULT_RESEARCH_LIMITS.max_calls == 360


async def test_limits_must_be_a_research_limits(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    from app.db import research_run as research_run_db

    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="bad-limits", domain="stripe.com"
    )
    with pytest.raises(TypeError):
        await research_job.research_company({"research_limits": {"max_calls": 1}}, str(run.id))


async def test_research_limits_validate():
    with pytest.raises(ValueError):
        ResearchLimits(llm_max_calls=0)
    with pytest.raises(ValueError):
        ResearchLimits(llm_max_output_tokens=0)


async def test_www_is_the_only_alias_ever_added():
    assert runner.allowed_hosts_for("stripe.com", allow_www=False) == frozenset({"stripe.com"})
    assert runner.allowed_hosts_for("stripe.com", allow_www=True) == frozenset(
        {"stripe.com", "www.stripe.com"}
    )
    limits = runner.limits_for("stripe.com", allow_www=True)
    assert limits.allowed_hosts == frozenset({"stripe.com", "www.stripe.com"})
    assert not any(
        host.startswith(("docs.", "support.", "dashboard.")) for host in limits.allowed_hosts
    )


async def test_db12_is_an_accepted_dedicated_test_db():
    facts = replace(_good_facts(), redis_db=12)
    assert runner.isolation_problems(facts, _args(redis_db=12)) == []


async def test_gemini_needs_its_own_key_and_model_and_not_anthropics():
    facts = replace(
        _good_facts(), anthropic_key_present=False, gemini_key_present=True, gemini_model="m"
    )
    assert runner.isolation_problems(facts, _args(extraction="gemini")) == []


async def test_the_runner_accepts_gemini_extraction():
    args = runner.parse_args(
        [
            "--database=inroad_sourcing_live_3",
            "--queue=arq:sourcing-live-3",
            f"--run-id={RUN_ID}",
            "--domain=stripe.com",
            "--extraction=gemini",
            "--redis-db=12",
            "--check",
        ]
    )
    assert args.extraction == "gemini"


@pytest.mark.parametrize(("extraction", "expected"), [("gemini", "gemini"), ("stub", None)])
async def test_the_worker_hands_the_job_its_provider(extraction, expected):
    worker = runner.build_worker("arq:sourcing-live-1", "example.com", extraction=extraction)
    ctx: dict = {}

    await worker.on_startup(ctx)

    assert ctx.get("extraction_provider") == expected
    assert ctx["research_limits"].llm_max_input_tokens == 8192


def _refuse_anthropic(**_):
    raise AssertionError("the Anthropic provider must not be built for a Gemini run")


async def _run_job_capturing_provider(db_session, monkeypatch, ctx, request_id):
    _patch_session_factory(monkeypatch, db_session)
    from app.db import research_run as research_run_db

    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id=request_id, domain="stripe.com"
    )
    seen: dict = {}

    def fake_gemini(**kwargs):
        seen.update(kwargs)
        return runner.StubExtractionProvider()

    async def fake_run(self, domain, *, skip_extractors=frozenset()):
        return _fake_research_result(domain)

    monkeypatch.setattr(research_job, "AnthropicProvider", _refuse_anthropic)
    monkeypatch.setattr(research_job, "GeminiProvider", fake_gemini)
    monkeypatch.setattr(CompanyResearchService, "run", fake_run)
    await research_job.research_company(ctx, str(run.id))
    return seen


async def test_the_runner_ctx_selects_gemini_with_the_test_limits(db_session, monkeypatch):
    monkeypatch.setattr(research_job.settings, "llm_provider", "anthropic")
    monkeypatch.setattr(research_job.settings, "anthropic_api_key", "")

    seen = await _run_job_capturing_provider(
        db_session,
        monkeypatch,
        {"research_limits": runner.TEST_LIMITS, "extraction_provider": "gemini"},
        "gemini-ctx",
    )

    assert seen["max_output_tokens"] == 2048
    assert seen["max_input_tokens"] == 8192
    assert seen["max_attempts"] == 2
    assert seen["call_budget"].max_calls == 40


async def test_llm_provider_setting_selects_gemini(db_session, monkeypatch):
    monkeypatch.setattr(research_job.settings, "llm_provider", "gemini")
    monkeypatch.setattr(research_job.settings, "anthropic_api_key", "")

    seen = await _run_job_capturing_provider(db_session, monkeypatch, {}, "gemini-setting")

    assert seen["max_input_tokens"] is None  # settings decide
    assert seen["call_budget"].max_calls == DEFAULT_RESEARCH_LIMITS.max_calls


async def test_an_unknown_provider_is_refused(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    from app.db import research_run as research_run_db

    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id="bad-provider", domain="stripe.com"
    )
    with pytest.raises(ValueError, match="unknown extraction provider"):
        await research_job.research_company({"extraction_provider": "cohere"}, str(run.id))


async def test_research_limits_validate_input_tokens():
    with pytest.raises(ValueError):
        ResearchLimits(llm_max_input_tokens=0)


async def test_the_first_live_test_can_run_on_a_smaller_call_budget():
    limits = runner.limits_for("stripe.com", allow_www=True, max_llm_calls=8)
    assert limits.max_calls == 8
    assert limits.llm_max_output_tokens == 2048
    assert limits.llm_max_input_tokens == 8192
    assert runner.limits_for("stripe.com").max_calls == 40
    with pytest.raises(ValueError):
        runner.limits_for("stripe.com", max_llm_calls=41)


async def test_the_worker_carries_the_smaller_budget():
    worker = runner.build_worker(
        "arq:sourcing-live-4", "stripe.com", allow_www=True, extraction="gemini", max_llm_calls=8
    )
    ctx: dict = {}
    await worker.on_startup(ctx)
    assert ctx["research_limits"].max_calls == 8
    assert ctx["extraction_provider"] == "gemini"


@pytest.mark.parametrize("db", [4, 5, 6, 9, 10, 11])
async def test_the_next_runs_redis_dbs_are_accepted(db):
    facts = replace(_good_facts(), redis_db=db)
    assert runner.isolation_problems(facts, _args(redis_db=db)) == []


def _logged(caplog, message):
    return [
        record.extra_fields
        for record in caplog.records
        if record.name == "app.jobs.research_company" and record.getMessage() == message
    ]


async def _run_labelled(db_session, monkeypatch, caplog, *, ctx, gemini, request_id):
    import logging

    caplog.set_level(logging.INFO, logger="app.jobs.research_company")
    _patch_session_factory(monkeypatch, db_session)
    from app.db import research_run as research_run_db

    run, _ = await research_run_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id=request_id, domain="stripe.com"
    )

    async def fake_run(self, domain, *, skip_extractors=frozenset()):
        return _fake_research_result(domain)

    monkeypatch.setattr(research_job, "AnthropicProvider", _refuse_anthropic)
    monkeypatch.setattr(research_job, "GeminiProvider", gemini)
    monkeypatch.setattr(CompanyResearchService, "run", fake_run)
    await research_job.research_company(ctx, str(run.id))
    return _logged(caplog, "research.started"), _logged(caplog, "research.llm_usage")


async def test_a_stub_run_reports_the_stub_provider(db_session, monkeypatch, caplog):
    monkeypatch.setattr(research_job.settings, "llm_provider", "gemini")
    started, usage = await _run_labelled(
        db_session,
        monkeypatch,
        caplog,
        ctx={"research_limits": runner.TEST_LIMITS},
        gemini=lambda **_: runner.StubExtractionProvider(),  # what --extraction stub installs
        request_id="label-stub",
    )
    assert [r["llm_provider"] for r in started] == ["stub"]
    assert [r["llm_provider"] for r in usage] == ["stub"]
    assert usage[0]["llm_calls"] == 0


async def test_a_gemini_run_reports_gemini_and_its_usage(db_session, monkeypatch, caplog):
    class FakeGemini(runner.StubExtractionProvider):
        name = "gemini"

    seen = {}

    def fake_gemini(**kwargs):
        seen.update(kwargs)
        budget = kwargs["call_budget"]
        budget.reserve()
        budget.record(120, 30)
        return FakeGemini()

    started, usage = await _run_labelled(
        db_session,
        monkeypatch,
        caplog,
        ctx={
            "research_limits": runner.limits_for("stripe.com", max_llm_calls=8),
            "extraction_provider": "gemini",
        },
        gemini=fake_gemini,
        request_id="label-gemini",
    )
    assert [r["llm_provider"] for r in started] == ["gemini"]
    assert (usage[0]["llm_provider"], usage[0]["llm_calls"], usage[0]["llm_max_calls"]) == (
        "gemini",
        1,
        8,
    )
    assert (usage[0]["input_tokens"], usage[0]["output_tokens"]) == (120, 30)


async def test_every_provider_names_itself():
    from app.llm.anthropic_provider import AnthropicProvider
    from app.llm.gemini_provider import GeminiProvider

    assert (AnthropicProvider.name, GeminiProvider.name, runner.StubExtractionProvider.name) == (
        "anthropic",
        "gemini",
        "stub",
    )


async def test_the_global_olostep_flag_does_not_block_the_runner(monkeypatch):
    """The run's budget comes from --olostep-max-calls; with the flag on and
    no budget, the job still gets none."""
    from app.domain.research_limits import ResearchLimits as Limits

    facts = replace(_good_facts(), flags={"olostep_collection_enabled": True})
    assert runner.isolation_problems(facts, _args()) == []
    other = replace(_good_facts(), flags={"people_collection_enabled": True})
    assert runner.isolation_problems(other, _args()) != []
    monkeypatch.setattr(research_job.settings, "olostep_collection_enabled", True)
    assert research_job.olostep_calls_for(runner.limits_for("example.com")) == 0
    assert (
        research_job.olostep_calls_for(Limits()) == research_job.settings.olostep_max_calls_per_run
    )
