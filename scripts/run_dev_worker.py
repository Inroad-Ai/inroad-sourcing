"""A long-running sourcing worker for the local full-stack app
(inroad-docs/local/introlee-local.sh). Unlike the production worker it:

- refuses to start unless DATABASE_URL, REDIS_URL and ARQ_QUEUE_NAME name one
  of the local profiles' own database, Redis DB and queue, so it can never
  consume another environment's jobs;
- runs company research, company signals and company people, each with its
  recovery sweep (acting only on that profile's own database), and the
  Hacker News hiring intake on the production schedule (it does nothing
  unless HN_INTAKE_ENABLED);
- uses stub extraction unless --extraction gemini (bounded by
  --max-llm-calls per run, every retry included) or --extraction fixture
  (no model: one "[fixture]" fact per page, quoting the page verbatim, so
  the real evidence check runs and every report section has something to
  render in an acceptance test - never real findings);
- crawls under the runner's bounded limits (10 pages, 20 requests), with the
  normal SSRF and robots protections and no fixed host list, so any public
  company can be researched;
- uses Olostep only as configured (OLOSTEP_COLLECTION_ENABLED plus a key),
  or a mocked, network-free Olostep with --mock-olostep for automated
  acceptance tests;
- runs company discovery on live Olostep (capped by
  COMPANY_DISCOVERY_MAX_CALLS_PER_RUN and the hourly run quota), or on the
  mock with --mock-olostep, which answers with IANA example domains;
- with --olostep-cassette PATH --cassette-mode record|replay, saves every
  Olostep answer to PATH, or answers from it with no network
  (scripts/olostep_cassette.py), for the matching eval.

    uv run python scripts/run_dev_worker.py --profile dev [--mock-olostep]
        [--extraction stub|gemini] [--max-llm-calls 40]
        [--olostep-cassette PATH --cassette-mode record|replay]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arq import cron, func  # noqa: E402
from arq.connections import RedisSettings  # noqa: E402
from arq.worker import Worker  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from app.ats.normalize import build_job  # noqa: E402
from app.core.logging import configure_logging  # noqa: E402
from app.core.redis import shutdown_redis_pool, startup_redis_pool  # noqa: E402
from app.core.settings import settings  # noqa: E402
from app.domain.job_board import BoardRef, BoardScan, ScanOutcome  # noqa: E402
from app.domain.llm import LLMStructuredResult  # noqa: E402
from app.domain.olostep import OlostepCallBudget, SearchHit  # noqa: E402
from app.domain.research_outcomes import RESEARCH_JOB_NAME  # noqa: E402
from app.jobs import collect_company_people as people_job  # noqa: E402
from app.jobs import collect_company_signals as signals_job  # noqa: E402
from app.jobs import discover_companies as discovery_job  # noqa: E402
from app.jobs import hn_intake as hn_intake_job  # noqa: E402
from app.jobs import hn_job_intake as hn_job_intake_job  # noqa: E402
from app.jobs import job_description_retention as job_description_retention_job  # noqa: E402
from app.jobs import portfolio_intake as portfolio_intake_job  # noqa: E402
from app.jobs import refresh_funding_index as funding_index_job  # noqa: E402
from app.jobs import refresh_job_index as refresh_job_index_job  # noqa: E402
from app.jobs import refresh_uk_sponsor_register as uk_register_job  # noqa: E402
from app.jobs import research_company as research_job  # noqa: E402
from app.net import web_access  # noqa: E402
from app.pipelines.founder_customers.jobs import find_customers as customer_search_job  # noqa: E402
from app.pipelines.founder_customers.jobs import read_product as product_read_job  # noqa: E402
from app.pipelines.industry_explore.jobs import (
    refresh_industries as industry_refresh_job,  # noqa: E402
)
from app.pipelines.industry_explore.jobs import seed_industry as industry_seed_job  # noqa: E402
from scripts.olostep_cassette import Cassette, client_factory  # noqa: E402
from scripts.run_one_research_job import TEST_LIMITS, StubExtractionProvider  # noqa: E402


@dataclass(frozen=True)
class Profile:
    database: str
    redis_db: int
    queue: str


PROFILES = {
    "dev": Profile("inroad_sourcing_dev", 3, "arq:sourcing-dev"),
    "acceptance": Profile("inroad_sourcing_acceptance", 13, "arq:sourcing-acceptance"),
    "validation": Profile("inroad_sourcing_validation", 11, "arq:sourcing-validation"),
    # Every free collector on, for the job seeker's evidence coverage.
    "signals": Profile("inroad_sourcing_signals", 6, "arq:sourcing-signals"),
}
MOCK_OLOSTEP_CALLS = 2
# Flags this worker may run with. Everything else that ends in _enabled
# (GDELT, the unsafe discovery fallback) must stay off.
ALLOWED_FLAGS = frozenset(
    {
        "olostep_collection_enabled",
        "signal_collection_enabled",
        "signal_provider_first_party_enabled",
        "people_collection_enabled",
        "people_provider_first_party_enabled",
        "people_read_enabled",
        "company_discovery_enabled",
        # Local places: Overture Maps' public files, no key.
        "customer_search_places_enabled",
        "job_ingestion_enabled",
        # Validated end to end: reads the
        # public HN API and company homepages, robots.txt first.
        "hn_intake_enabled",
        "hn_job_intake_enabled",
        "funding_index_enabled",
        "portfolio_intake_enabled",
        # Re-scans boards discovery proved (public ATS APIs only).
        "job_index_refresh_enabled",
        # Clears descriptions of postings unseen for the retention window.
        "job_description_retention_enabled",
        # Daily gov.uk register download (two fixed gov.uk hosts).
        "uk_sponsor_register_enabled",
        # Discovery's open-web search, read by Gemini under a per-run budget.
        "company_discovery_open_web_enabled",
        # Discovery's web track when the job index has too few matches
        # (Olostep, under its own per-run call cap).
        "runtime_search_enabled",
        # Founder customer search; its stages spend from the run's own budgets.
        "customer_search_enabled",
        # Explore the industry: seeds and builds industries people asked for,
        # under the refresh policy's own call caps.
        "industry_explore_enabled",
    }
)
# The signals profile also runs every keyless collector and the opportunity
# index. GDELT and the signal discovery fallback stay off: neither has passed
# its gates.
SIGNALS_FLAGS = ALLOWED_FLAGS | frozenset(
    {
        "opportunity_index_enabled",
        "ats_refresh_enabled",
        "register_processing_enabled",
        "bluesky_intake_enabled",
        "sec_edgar_intake_enabled",
        "ireland_cro_intake_enabled",
        "singapore_acra_intake_enabled",
        "canada_corporations_intake_enabled",
        "nl_ind_register_enabled",
        "sbir_intake_enabled",
        "yc_intake_enabled",
        "betalist_intake_enabled",
        "norway_brreg_intake_enabled",
        "finland_prh_intake_enabled",
        "czech_ares_intake_enabled",
        "estonia_ariregister_intake_enabled",
        "gleif_lei_intake_enabled",
        "eu_cordis_intake_enabled",
        "us_usaspending_intake_enabled",
        "eu_ted_intake_enabled",
        "israel_companies_intake_enabled",
        "eic_accelerator_intake_enabled",
        "ats_board_list_intake_enabled",
        "nih_reporter_intake_enabled",
        "innovate_uk_intake_enabled",
        "wikidata_founders_intake_enabled",
        "remotive_jobs_intake_enabled",
        "remoteok_jobs_intake_enabled",
        "yc_founders_enabled",
        "hn_hiring_contacts_enabled",
        "jobboard_deutschland_intake_enabled",
        "jobtech_se_intake_enabled",
        "weworkremotely_intake_enabled",
        "himalayas_intake_enabled",
        "jobicy_intake_enabled",
        "workingnomads_intake_enabled",
        "myjobmag_intake_enabled",
        "nodesk_intake_enabled",
        "landingjobs_intake_enabled",
        "workinluxembourg_jobs_enabled",
    }
)
MAX_LLM_CALLS_CAP = 40
FIXTURE_TAG = "[fixture]"
MOCK_PAGE_NOTE = "This page content is a fixture from the mocked Olostep provider, not real data."


class MockOlostep:
    """Network-free Olostep for acceptance tests. A leadership search finds
    `/leadership` on the company's own domain; a scrape returns a page that
    says it is a fixture. Spends the run's budget like the real client."""

    host = "mock.olostep.invalid"

    def __init__(self, *, budget: OlostepCallBudget, **_: Any) -> None:
        self._budget = budget

    async def search(self, query: str) -> list[SearchHit]:
        self._budget.reserve()
        if "site:boards.greenhouse.io" in query:  # a discovery query
            role = query.split('"')[1] if query.count('"') >= 2 else "Engineer"
            return [
                SearchHit("https://example.com/careers/1", f"{role} - Careers", MOCK_PAGE_NOTE),
                SearchHit(
                    "https://boards.greenhouse.io/exampleorg/jobs/1", f"{role} at Example Org"
                ),
                SearchHit(
                    "https://www.linkedin.com/jobs/view/1",
                    f"Example Net hiring {role} in Remote | LinkedIn",
                ),
                SearchHit("https://www.indeed.com/q-jobs.html", f"{role} Jobs"),
            ]
        if query.endswith("official website"):  # a discovery name resolution
            name = query.split('"')[1].lower()
            return [SearchHit(f"https://{name.replace('example ', 'example.')}/")]
        domain = query.split()[0].removeprefix("site:")
        if "leadership" in query:
            return [SearchHit(f"https://{domain}/leadership", "Leadership")]
        return []

    async def scrape(self, url: str) -> str:
        self._budget.reserve()
        host = urlsplit(url).hostname or ""
        return (
            f"# Leadership at {host}\n\n{MOCK_PAGE_NOTE}\n\n"
            "The leadership team page lists the company's executives. "
            + "It is used only to exercise provenance in the local acceptance test. "
            * 6
        )

    async def aclose(self) -> None:
        return None


class FixtureExtractionProvider:
    """No model call. Each extractor gets one candidate whose evidence is
    the start of the page itself, so the evidence verifier accepts it and
    the dossier, report and coverage paths all run. Every value is tagged
    FIXTURE_TAG: this is test data about the pipeline, not the company."""

    name = "fixture"

    async def generate_structured(
        self, *, system_prompt: str, source_data: str, schema: type[Any]
    ) -> LLMStructuredResult:
        quote = " ".join(source_data.split())[:80].strip()
        evidence = [{"quote": quote}] if quote else []
        label = f"{FIXTURE_TAG} {quote[:40]}".strip()
        shapes: dict[str, dict[str, Any]] = {
            "CompanyProfileExtraction": {
                "facts": [{"fact_type": "company_description", "text": label, "evidence": evidence}]
            },
            "ProductExtraction": {
                "products": [
                    {"name": f"{FIXTURE_TAG} product", "description": label, "evidence": evidence}
                ]
            },
            "LeadershipExtraction": {
                "leaders": [{"name": "Fixture Leader", "title": FIXTURE_TAG, "evidence": evidence}]
            },
            "EngineeringExtraction": {
                "facts": [{"fact_type": "technology", "text": label, "evidence": evidence}]
            },
            "HiringExtraction": {
                "facts": [{"fact_type": "hiring_area", "text": label, "evidence": evidence}]
            },
        }
        return LLMStructuredResult(
            value=schema.model_validate(shapes.get(schema.__name__, {})),
            provider="fixture",
            model="fixture",
            input_tokens=0,
            output_tokens=0,
            latency_ms=0,
        )


def problems_for(profile: Profile, *, allowed: frozenset[str] = ALLOWED_FLAGS) -> list[str]:
    problems = []
    url = urlsplit(settings.database_url)
    if url.hostname not in ("localhost", "127.0.0.1"):
        problems.append("database host is not local")
    if url.path.lstrip("/") != profile.database:
        problems.append(f"DATABASE_URL must name {profile.database}")
    if RedisSettings.from_dsn(settings.redis_url).database != profile.redis_db:
        problems.append(f"REDIS_URL must select DB {profile.redis_db}")
    if settings.arq_queue_name != profile.queue:
        problems.append(f"ARQ_QUEUE_NAME must be {profile.queue}")
    for name in type(settings).model_fields:
        if name.endswith("_enabled") and name not in allowed and getattr(settings, name):
            problems.append(f"{name} must stay off for the local worker")
    return problems


def _job_name(job: Any) -> str:
    return getattr(job, "name", None) or job.__name__


def build_worker(
    *,
    mock_olostep: bool,
    extraction: str = "stub",
    max_llm_calls: int = MAX_LLM_CALLS_CAP,
    every_cron: bool = False,
) -> Worker:
    limits = replace(
        TEST_LIMITS,
        allowed_hosts=None,
        # A paid model answers fast, so these are wider than the first live run's
        # ceilings: more pages read, more in flight, and time to finish them.
        crawl=replace(TEST_LIMITS.crawl, max_pages=16, max_total_requests=32),
        extraction=replace(
            TEST_LIMITS.extraction,
            max_documents=16,
            max_total_tasks=40,
            per_extractor_task_limit=8,
            max_concurrent_llm_calls=6,
            overall_extraction_deadline_seconds=240.0,
        ),
        olostep_max_calls=MOCK_OLOSTEP_CALLS if mock_olostep else None,
        llm_max_calls=max_llm_calls,
    )

    async def startup(ctx: dict[str, Any]) -> None:
        configure_logging()
        ctx["research_limits"] = limits
        if extraction == "gemini":
            ctx["extraction_provider"] = "gemini"
        # The industry refresh enqueues its news reads through the shared pool.
        await startup_redis_pool()

    async def shutdown(ctx: dict[str, Any]) -> None:
        await shutdown_redis_pool()

    crons = [
        cron(
            research_job.recover_research_runs,
            minute=set(range(0, 60, research_job.SWEEP_INTERVAL_MINUTES)),
            run_at_startup=False,
        ),
        cron(
            discovery_job.recover_discovery_runs,
            minute=set(range(1, 60, discovery_job.SWEEP_INTERVAL_MINUTES)),
            run_at_startup=False,
        ),
        cron(
            customer_search_job.recover_customer_searches,
            minute=set(range(2, 60, customer_search_job.SWEEP_INTERVAL_MINUTES)),
            run_at_startup=False,
        ),
        cron(
            product_read_job.recover_product_reads,
            minute=set(range(4, 60, customer_search_job.SWEEP_INTERVAL_MINUTES)),
            run_at_startup=False,
        ),
        cron(
            signals_job.recover_signal_runs,
            minute=set(range(0, 60, signals_job.SWEEP_INTERVAL_MINUTES)),
            run_at_startup=False,
        ),
        cron(
            people_job.recover_people_runs,
            minute=set(range(0, 60, people_job.SWEEP_INTERVAL_MINUTES)),
            run_at_startup=False,
        ),
        hn_intake_job.cron_job(),
        hn_job_intake_job.cron_job(),
        funding_index_job.cron_job(),
        portfolio_intake_job.cron_job(),
        refresh_job_index_job.cron_job(),
        job_description_retention_job.cron_job(),
        uk_register_job.cron_job(),
        *industry_refresh_job.cron_jobs(),
    ]
    if every_cron:
        # Each production cron re-checks its own flag, so adding them all is
        # safe: problems_for() has already refused any flag not allowed here.
        from app.jobs.worker import WorkerSettings

        have = {job.name for job in crons}
        crons += [job for job in WorkerSettings.cron_jobs if job.name not in have]

    functions: list[Any] = [
        func(
            research_job.research_company,
            name=RESEARCH_JOB_NAME,
            timeout=research_job.JOB_TIMEOUT_SECONDS,
            max_tries=research_job.JOB_MAX_TRIES,
        ),
        signals_job.collect_company_signals,
        func(
            discovery_job.discover_companies,
            timeout=discovery_job.JOB_TIMEOUT_SECONDS,
            max_tries=2,
        ),
        func(
            customer_search_job.find_customers,
            timeout=customer_search_job.JOB_TIMEOUT_SECONDS,
            max_tries=2,
        ),
        func(
            product_read_job.read_product,
            timeout=product_read_job.JOB_TIMEOUT_SECONDS,
            max_tries=2,
        ),
        # Explore the industry: the seed of an asked-for industry, then its
        # build. Retries belong to the refresh row's claim, not arq.
        func(
            industry_refresh_job.refresh_industry,
            timeout=industry_refresh_job.JOB_TIMEOUT_SECONDS,
            max_tries=1,
        ),
        func(
            industry_seed_job.seed_industry,
            timeout=industry_seed_job.SEED_TIMEOUT_SECONDS,
            max_tries=1,
        ),
        func(
            people_job.collect_company_people,
            name=people_job.JOB_NAME,
            timeout=people_job.JOB_TIMEOUT_SECONDS,
            max_tries=people_job.JOB_MAX_TRIES,
        ),
    ]
    if every_cron:
        # The production sweeps enqueue these (find_people, ...): register them
        # too, or recovered jobs fail with "function not found".
        named = {_job_name(f) for f in functions}
        functions += [f for f in WorkerSettings.functions if _job_name(f) not in named]

    return Worker(
        functions=functions,
        cron_jobs=crons,
        queue_name=settings.arq_queue_name,
        redis_settings=RedisSettings.from_dsn(settings.redis_url),
        on_startup=startup,
        on_shutdown=shutdown,
        handle_signals=True,
        allow_abort_jobs=False,
        max_jobs=3,
    )


def _use_olostep(build: Any) -> None:
    """Every job's Olostep in the shared web pool is built by `build` instead."""
    spec = web_access.PROVIDERS["olostep"]
    web_access.PROVIDERS["olostep"] = replace(spec, build=build)


def install_cassette(cassette: Cassette) -> None:
    _use_olostep(client_factory(cassette, web_access.PROVIDERS["olostep"].build))
    if cassette.mode == "replay" and not settings.olostep_api_key.get_secret_value():
        settings.olostep_api_key = SecretStr("replay")


MOCK_ROLES = (
    "Software Engineer",
    "Backend Engineer",
    "Frontend Engineer",
    "Full Stack Engineer",
    "Product Manager",
    "Designer",
    "Data Analyst",
)


class MockBoards:
    """Network-free board scans for acceptance tests: every board lists one
    fixture posting per common role, in Berlin and remote worldwide."""

    async def scan_boards(self, refs: Any, *, prefer: Any = None) -> dict[BoardRef, BoardScan]:
        now = datetime.now(UTC)
        return {
            ref: BoardScan(
                ref=ref,
                observed_at=now,
                outcome=ScanOutcome.COMPLETE,
                jobs=[
                    job
                    for index, role in enumerate(MOCK_ROLES, start=1)
                    if (
                        job := build_job(
                            external_id=str(index),
                            title=f"{role}",
                            source_url=f"https://boards.greenhouse.io/{ref.token}/jobs/{index}",
                            locations=["Berlin, Germany", "Remote - Worldwide"],
                            description=MOCK_PAGE_NOTE,
                        )
                    )
                    is not None
                ],
                completed_at=now,
            )
            for ref in refs
        }


class MockPages:
    """A fixture board page names example.<x> for board example<x>, and a
    fixture site example.<x> links board example<x>."""

    async def board_page(self, url: str) -> str | None:
        token = url.rstrip("/").rsplit("/", 1)[-1]
        if not token.startswith("example"):
            return None
        return f'<script>{{"logo":{{"href":"https://example.{token[7:]}/"}}}}</script>'

    async def site_pages(self, domain: str) -> list[tuple[str, str, bool]]:
        token = domain.replace(".", "")
        page = f'<a href="https://boards.greenhouse.io/{token}">Jobs</a>'
        return [(f"https://{domain}/careers", page, True)]


def install_stubs(*, mock_olostep: bool, extraction: str) -> None:
    research_job.AnthropicProvider = lambda **_: StubExtractionProvider()  # type: ignore[assignment,misc]
    if extraction == "fixture":
        research_job.AnthropicProvider = lambda **_: FixtureExtractionProvider()  # type: ignore[assignment,misc]
        research_job.GeminiProvider = lambda **_: FixtureExtractionProvider()  # type: ignore[assignment,misc]
    if extraction == "stub":
        research_job.GeminiProvider = lambda **_: StubExtractionProvider()  # type: ignore[assignment,misc]
    if mock_olostep:
        _use_olostep(MockOlostep)
        discovery_job._scanner = MockBoards  # type: ignore[assignment]
        discovery_job.PageReader = lambda *_args: MockPages()  # type: ignore[assignment,misc]
        if not settings.olostep_api_key.get_secret_value():
            settings.olostep_api_key = SecretStr("mock")


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile", required=True, choices=sorted(PROFILES))
    parser.add_argument("--mock-olostep", action="store_true")
    parser.add_argument(
        "--extraction", choices=("stub", "fixture", "gemini", "llm"), default="stub"
    )
    parser.add_argument("--max-llm-calls", type=int, default=MAX_LLM_CALLS_CAP)
    parser.add_argument("--olostep-cassette", type=Path)
    parser.add_argument("--cassette-mode", choices=("record", "replay", "extend"))
    parser.add_argument("--max-live-calls", type=int, help="ceiling for a recording")
    parser.add_argument("--check", action="store_true", help="run the checks only")
    args = parser.parse_args(argv)
    profile = PROFILES[args.profile]
    every_cron = args.profile == "signals"
    problems = problems_for(profile, allowed=SIGNALS_FLAGS if every_cron else ALLOWED_FLAGS)
    if args.extraction in ("gemini", "llm"):
        if args.extraction == "gemini" and not (settings.gemini_api_key and settings.gemini_model):
            problems.append("--extraction gemini needs GEMINI_API_KEY and GEMINI_MODEL")
        if not 1 <= args.max_llm_calls <= MAX_LLM_CALLS_CAP:
            problems.append(f"--max-llm-calls must be between 1 and {MAX_LLM_CALLS_CAP}")
    if bool(args.olostep_cassette) != bool(args.cassette_mode):
        problems.append("--olostep-cassette and --cassette-mode go together")
    if args.olostep_cassette and args.mock_olostep:
        problems.append("--olostep-cassette and --mock-olostep are exclusive")
    if args.cassette_mode == "replay" and not args.olostep_cassette.exists():
        problems.append(f"no cassette to replay at {args.olostep_cassette}")
    if problems:
        print("REFUSING TO START:")
        for problem in problems:
            print(f"  - {problem}")
        return 2
    olostep = (
        f"mocked ({MOCK_OLOSTEP_CALLS} calls/run)"
        if args.mock_olostep
        else f"cassette {args.cassette_mode} ({args.olostep_cassette})"
        if args.olostep_cassette
        else (
            f"live ({settings.olostep_max_calls_per_run} calls/run)"
            if settings.olostep_collection_enabled and settings.olostep_api_key.get_secret_value()
            else "off"
        )
    )
    extraction = (
        f"gemini {settings.gemini_model} ({args.max_llm_calls} calls/run)"
        if args.extraction == "gemini"
        else f"{settings.llm_provider} with {settings.llm_fallback_provider or 'no'} fallback"
        if args.extraction == "llm"
        else args.extraction
    )
    collectors = [
        name
        for name, on in (
            ("signals", settings.signal_collection_enabled),
            ("people", settings.people_collection_enabled),
            ("hn", settings.hn_intake_enabled),
            ("hn-jobs", settings.hn_job_intake_enabled),
            ("opportunity-index", settings.opportunity_index_enabled),
            ("register-processing", settings.register_processing_enabled),
        )
        if on
    ]
    print(
        f"local sourcing worker: profile={args.profile} extraction={extraction} "
        f"olostep={olostep} collectors=research{''.join('+' + c for c in collectors)}"
    )
    if args.check:
        return 0
    install_stubs(mock_olostep=args.mock_olostep, extraction=args.extraction)
    if args.olostep_cassette:
        install_cassette(
            Cassette(args.olostep_cassette, args.cassette_mode, max_live=args.max_live_calls)
        )
    if every_cron:
        print(f"olostep daily cap: {settings.olostep_max_calls_per_day or 'none'}")
    worker = build_worker(
        mock_olostep=args.mock_olostep,
        extraction=args.extraction,
        max_llm_calls=args.max_llm_calls,
        every_cron=every_cron,
    )
    try:
        await worker.async_run()
    finally:
        await worker.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
