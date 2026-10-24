"""Run exactly one research job from an isolated queue, then exit.

For the first controlled live crawl. Refuses to start unless every isolation
check passes; `--check` runs the checks (read-only) and stops there. The
worker registers only `research_company`, schedules no cron or recovery
sweep, takes at most one job (max_jobs=1, burst, max_burst_jobs=1,
max_tries=1), and runs it under TEST_LIMITS. The claim fencing, deadlines and
SSRF checks are the production code's own.

Usage (environment points the app at the disposable database and DB 13):

    DATABASE_URL=.../inroad_sourcing_live_1 REDIS_URL=redis://localhost:6379/13 \\
    ARQ_QUEUE_NAME=arq:sourcing-live-1 \\
    uv run python scripts/run_one_research_job.py --database inroad_sourcing_live_1 \\
        --queue arq:sourcing-live-1 --run-id <uuid> --domain example.com \\
        --redis-db 13 --extraction stub|anthropic|gemini [--allow-www] [--check]

`--extraction gemini` needs GEMINI_API_KEY and GEMINI_MODEL and never builds
the Anthropic provider (nor needs its key); LLM_PROVIDER is overridden for
this one job.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alembic.config import Config  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402
from arq import func  # noqa: E402
from arq.connections import RedisSettings, create_pool  # noqa: E402
from arq.worker import Worker  # noqa: E402
from pydantic import BaseModel  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.core.logging import configure_logging  # noqa: E402
from app.core.settings import settings  # noqa: E402
from app.domain.extraction import DEFAULT_EXTRACTION_POLICY  # noqa: E402
from app.domain.llm import LLMStructuredResult  # noqa: E402
from app.domain.research_limits import ResearchLimits  # noqa: E402
from app.domain.research_outcomes import RESEARCH_JOB_NAME, research_job_id  # noqa: E402
from app.domain.website_crawl import DEFAULT_CRAWL_POLICY  # noqa: E402
from app.domain.website_discovery import DEFAULT_POLICY as DEFAULT_DISCOVERY_POLICY  # noqa: E402
from app.jobs import research_company as research_job  # noqa: E402
from app.utils.domain import research_target  # noqa: E402

# Dedicated test Redis DBs, one per isolated run: 13 held live-1, 12 live-2,
# 11 live-3, 10 live-4, 9 the browser end-to-end run (live-5), 6 the first
# live Olostep run (live-6), 5 and 4 linear.app (live-7, live-8). 0 is
# development, 14 the test suite, 15 the A-03 smoke; 7 and 8 belong to
# inroad-api's tests and e2e.
TEST_REDIS_DBS = frozenset({4, 5, 6, 9, 10, 11, 12, 13})
DATABASE_PATTERN = re.compile(r"^inroad_sourcing_live_[0-9]+$")
QUEUE_PATTERN = re.compile(r"^arq:sourcing-live-[0-9]+$")
PROTECTED_DATABASES = frozenset(
    {
        "postgres",
        "inroad",
        "inroad_api",
        "inroad_test",
        "inroad_sourcing_test",
        "inroad_sourcing_p4_test",
        "inroad_sourcing_people_migration_test",
        "inroad_sourcing_signal_migration_test",
    }
)
PROTECTED_QUEUES = frozenset({"arq:queue", "arq:sourcing", "arq:sourcing-smoke"})
# Tables that must be empty: anything here means people, signals, ATS or a
# previous run already wrote to this database.
MUST_BE_EMPTY = (
    "source_documents",
    "structured_facts",
    "evidence_excerpts",
    "job_postings",
    "job_board_scans",
    "people_runs",
    "persons",
    "people_pages",
    "signal_runs",
    "company_signals",
)
ALLOWED_DB13_KEY_PREFIXES = ("sourcing:research:quota:",)

# The first live run's ceilings: a third of the default crawl, a sixth of the
# default extraction, and a hard call budget. Worst case 40 calls x (<= 2,225
# input + 2,048 output tokens); Gemini also refuses any request over 8,192
# input tokens before sending it, and stops the run if a response reports more
# than either per-request limit.
TEST_LIMITS = ResearchLimits(
    discovery=replace(DEFAULT_DISCOVERY_POLICY, max_total_requests=20, max_sitemaps=5),
    crawl=replace(DEFAULT_CRAWL_POLICY, max_pages=10, max_total_requests=20),
    extraction=replace(
        DEFAULT_EXTRACTION_POLICY,
        max_documents=10,
        max_total_tasks=20,
        per_extractor_task_limit=5,
        max_attempts=2,
        max_concurrent_llm_calls=2,
        overall_extraction_deadline_seconds=120.0,
    ),
    llm_max_output_tokens=2048,
    llm_max_input_tokens=8192,
    llm_max_calls=40,
    # Off unless --olostep-max-calls grants this one run a budget.
    olostep_max_calls=0,
)
OLOSTEP_MAX_CALLS_CAP = 8
RUNNER_CONTROLLED_FLAGS = frozenset({"olostep_collection_enabled"})


@dataclass
class Facts:
    """What the read-only checks found. Collected first, judged separately."""

    db_host: str | None = None
    db_name: str | None = None
    db_revision: str | None = None
    head_revision: str | None = None
    runs: list[dict[str, Any]] = field(default_factory=list)
    nonempty_tables: dict[str, int] = field(default_factory=dict)
    flags: dict[str, bool] = field(default_factory=dict)
    redis_db: int | None = None
    configured_queue: str | None = None
    queued_job_ids: list[str] = field(default_factory=list)
    worker_listening: bool = False
    db13_other_keys: list[str] = field(default_factory=list)
    anthropic_key_present: bool = False
    gemini_key_present: bool = False
    gemini_model: str = ""
    olostep_key_present: bool = False


def isolation_problems(facts: Facts, args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    if facts.db_host not in ("localhost", "127.0.0.1"):
        problems.append("database host is not local")
    if facts.db_name != args.database:
        problems.append("DATABASE_URL does not name --database")
    if not DATABASE_PATTERN.match(args.database or "") or args.database in PROTECTED_DATABASES:
        problems.append("--database must be a disposable inroad_sourcing_live_N database")
    if facts.db_revision is None or facts.db_revision != facts.head_revision:
        problems.append("database is not migrated to the code's head revision")
    if len(facts.runs) != 1:
        problems.append(f"expected exactly 1 research run, found {len(facts.runs)}")
    else:
        run = facts.runs[0]
        expected = {
            "id": str(args.run_id),
            "domain": args.domain,
            "status": "pending",
            "attempt": 0,
            "caller_service": "inroad-api",
        }
        for key, value in expected.items():
            if run.get(key) != value:
                problems.append(f"research run {key} is {run.get(key)!r}, expected {value!r}")
    if research_target(args.domain) != args.domain:
        problems.append("--domain is not a normalized public research target")
    for table, rows in facts.nonempty_tables.items():
        problems.append(f"sourcing.{table} already has {rows} rows")
    for flag, value in facts.flags.items():
        # The runner sets the run's Olostep budget itself (--olostep-max-calls,
        # 0 by default), so the global Olostep flag never reaches its job.
        if value and flag not in RUNNER_CONTROLLED_FLAGS:
            problems.append(f"{flag} is enabled")
    if args.redis_db not in TEST_REDIS_DBS:
        problems.append(f"--redis-db must be one of {sorted(TEST_REDIS_DBS)}")
    if facts.redis_db != args.redis_db:
        problems.append("REDIS_URL does not select --redis-db")
    if facts.configured_queue != args.queue:
        problems.append("ARQ_QUEUE_NAME does not match --queue")
    if not QUEUE_PATTERN.match(args.queue or "") or args.queue in PROTECTED_QUEUES:
        problems.append("--queue must be a dedicated arq:sourcing-live-N queue")
    if facts.queued_job_ids != [research_job_id(args.run_id, 0)]:
        problems.append("the queue must hold exactly this run's first job")
    if facts.worker_listening:
        problems.append("another worker is already serving this queue")
    if facts.db13_other_keys:
        problems.append(
            f"unexpected keys in Redis DB {facts.redis_db}: {sorted(facts.db13_other_keys)[:5]}"
        )
    if args.extraction == "anthropic" and not facts.anthropic_key_present:
        problems.append("--extraction anthropic needs ANTHROPIC_API_KEY")
    if args.extraction == "gemini" and not facts.gemini_key_present:
        problems.append("--extraction gemini needs GEMINI_API_KEY")
    olostep_calls = getattr(args, "olostep_max_calls", 0) or 0
    if not 0 <= olostep_calls <= OLOSTEP_MAX_CALLS_CAP:
        problems.append(f"--olostep-max-calls must be between 0 and {OLOSTEP_MAX_CALLS_CAP}")
    if olostep_calls and not facts.olostep_key_present:
        problems.append("--olostep-max-calls needs OLOSTEP_API_KEY in inroad-sourcing")
    max_llm_calls = getattr(args, "max_llm_calls", None)
    if max_llm_calls is not None and not 1 <= max_llm_calls <= TEST_LIMITS.max_calls:
        problems.append(f"--max-llm-calls must be between 1 and {TEST_LIMITS.max_calls}")
    if args.extraction == "gemini" and not facts.gemini_model:
        problems.append("--extraction gemini needs GEMINI_MODEL")
    return problems


async def collect_facts(args: argparse.Namespace) -> Facts:
    facts = Facts()
    url = urlsplit(settings.database_url)
    facts.db_host, facts.db_name = url.hostname, url.path.lstrip("/")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    facts.head_revision = ScriptDirectory.from_config(config).get_current_head()
    facts.flags = {
        name: bool(getattr(settings, name))
        for name in type(settings).model_fields
        if name.endswith("_enabled")
    }
    facts.anthropic_key_present = bool(settings.anthropic_api_key)
    facts.gemini_key_present = bool(settings.gemini_api_key)
    facts.gemini_model = settings.gemini_model
    facts.olostep_key_present = bool(settings.olostep_api_key.get_secret_value())

    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            facts.db_revision = await connection.scalar(
                text("SELECT version_num FROM sourcing.alembic_version")
            )
            rows = await connection.execute(
                text(
                    "SELECT id::text AS id, domain, status, attempt, caller_service "
                    "FROM sourcing.research_runs"
                )
            )
            facts.runs = [dict(row._mapping) for row in rows]
            for table in MUST_BE_EMPTY:
                count = await connection.scalar(text(f"SELECT count(*) FROM sourcing.{table}"))
                if count:
                    facts.nonempty_tables[table] = int(count)
            await connection.rollback()
    finally:
        await engine.dispose()

    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    facts.redis_db = redis_settings.database
    facts.configured_queue = settings.arq_queue_name
    redis = await create_pool(redis_settings)
    try:
        queue = args.queue
        facts.queued_job_ids = [
            job.decode() if isinstance(job, bytes) else job
            for job in await redis.zrange(queue, 0, -1)
        ]
        facts.worker_listening = bool(await redis.exists(f"{queue}:health-check"))
        expected = {queue, f"arq:job:{research_job_id(args.run_id, 0)}"}
        async for key in redis.scan_iter("*"):
            name = key.decode() if isinstance(key, bytes) else key
            if name not in expected and not name.startswith(ALLOWED_DB13_KEY_PREFIXES):
                facts.db13_other_keys.append(name)
    finally:
        await redis.aclose()
    return facts


class StubExtractionProvider:
    """No model call: every extractor gets an empty result, so the crawl is
    real and extraction contributes nothing and costs nothing."""

    name = "stub"

    async def generate_structured(
        self, *, system_prompt: str, source_data: str, schema: type[BaseModel]
    ) -> LLMStructuredResult:
        return LLMStructuredResult(
            value=schema(),
            provider="stub",
            model="stub",
            input_tokens=0,
            output_tokens=0,
            latency_ms=0,
        )


def allowed_hosts_for(domain: str, *, allow_www: bool) -> frozenset[str]:
    """The approved host, plus its www alias when asked - the only other
    host the scope policy treats as the same site. Never other subdomains."""
    return frozenset({domain, f"www.{domain}"} if allow_www else {domain})


def limits_for(
    domain: str,
    *,
    allow_www: bool = False,
    max_llm_calls: int | None = None,
    olostep_max_calls: int = 0,
) -> ResearchLimits:
    """TEST_LIMITS, confined to the approved host(s), optionally with a
    smaller call budget - never a larger one."""
    calls = TEST_LIMITS.max_calls if max_llm_calls is None else max_llm_calls
    if not 1 <= calls <= TEST_LIMITS.max_calls:
        raise ValueError(f"max_llm_calls must be between 1 and {TEST_LIMITS.max_calls}")
    if not 0 <= olostep_max_calls <= OLOSTEP_MAX_CALLS_CAP:
        raise ValueError(f"olostep_max_calls must be between 0 and {OLOSTEP_MAX_CALLS_CAP}")
    return replace(
        TEST_LIMITS,
        allowed_hosts=allowed_hosts_for(domain, allow_www=allow_www),
        llm_max_calls=calls,
        olostep_max_calls=olostep_max_calls,
    )


def build_worker(
    queue: str,
    domain: str,
    *,
    allow_www: bool = False,
    extraction: str = "stub",
    max_llm_calls: int | None = None,
    olostep_max_calls: int = 0,
) -> Worker:
    limits = limits_for(
        domain,
        allow_www=allow_www,
        max_llm_calls=max_llm_calls,
        olostep_max_calls=olostep_max_calls,
    )

    async def startup(ctx: dict[str, Any]) -> None:
        configure_logging()
        ctx["research_limits"] = limits
        if extraction != "stub":
            ctx["extraction_provider"] = extraction

    return Worker(
        functions=[
            func(
                research_job.research_company,
                name=RESEARCH_JOB_NAME,
                timeout=research_job.JOB_TIMEOUT_SECONDS,
                max_tries=1,
            )
        ],
        queue_name=queue,
        cron_jobs=None,
        redis_settings=RedisSettings.from_dsn(settings.redis_url),
        burst=True,
        max_jobs=1,
        max_burst_jobs=1,
        max_tries=1,
        on_startup=startup,
        handle_signals=True,
        allow_abort_jobs=False,
        keep_result=3600,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--database", required=True)
    parser.add_argument("--queue", required=True)
    parser.add_argument("--run-id", required=True, type=uuid.UUID)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--extraction", required=True, choices=("stub", "anthropic", "gemini"))
    parser.add_argument("--redis-db", required=True, type=int)
    parser.add_argument(
        "--allow-www", action="store_true", help="also allow www.<domain>, and nothing else"
    )
    parser.add_argument(
        "--max-llm-calls",
        type=int,
        default=None,
        help=f"billable model requests for the run, retries included (1-{TEST_LIMITS.max_calls})",
    )
    parser.add_argument(
        "--olostep-max-calls",
        type=int,
        default=0,
        help=f"billable Olostep requests for the run (0 = off, at most {OLOSTEP_MAX_CALLS_CAP})",
    )
    parser.add_argument("--check", action="store_true", help="run the checks only")
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    hosts = sorted(allowed_hosts_for(args.domain, allow_www=args.allow_www))
    problems = isolation_problems(await collect_facts(args), args)
    if problems:
        print("REFUSING TO RUN:")
        for problem in problems:
            print(f"  - {problem}")
        return 2
    print(f"isolation checks passed (hosts: {hosts}, extraction: {args.extraction})")
    limits = limits_for(
        args.domain,
        allow_www=args.allow_www,
        max_llm_calls=args.max_llm_calls,
        olostep_max_calls=args.olostep_max_calls,
    )
    print(
        f"llm budget: {limits.max_calls} calls, {limits.llm_max_output_tokens} output / "
        f"{limits.llm_max_input_tokens} input tokens per request; "
        f"olostep: {limits.olostep_max_calls or 'off'}"
    )
    if args.extraction == "gemini":
        print(
            f"gemini model: {settings.gemini_model} thinking_level: "
            f"{settings.gemini_thinking_level} thinking_budget: {settings.gemini_thinking_budget}"
        )
    if args.check:
        return 0
    if args.extraction == "stub":
        research_job.AnthropicProvider = lambda **_: StubExtractionProvider()  # type: ignore[assignment,misc]
        research_job.GeminiProvider = lambda **_: StubExtractionProvider()  # type: ignore[assignment,misc]
    worker = build_worker(
        args.queue,
        args.domain,
        allow_www=args.allow_www,
        extraction=args.extraction,
        max_llm_calls=args.max_llm_calls,
        olostep_max_calls=args.olostep_max_calls,
    )
    try:
        await worker.async_run()
    finally:
        await worker.close()
    print(
        f"jobs complete={worker.jobs_complete} failed={worker.jobs_failed} "
        f"retried={worker.jobs_retried}"
    )
    return 0 if (worker.jobs_complete, worker.jobs_failed) == (1, 0) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
