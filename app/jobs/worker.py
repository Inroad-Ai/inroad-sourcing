"""arq worker entrypoint: `arq app.jobs.worker.WorkerSettings`. Runs as its
own process alongside the FastAPI app - not started by it, so it needs its
own logging setup; app.main's configure_logging() call never runs here."""

from __future__ import annotations

from functools import wraps
from typing import Any

from arq import cron, func
from arq.connections import RedisSettings

from app.core.logging import configure_logging
from app.core.settings import settings
from app.core.telemetry import capture_exception, init_observability
from app.jobs.bluesky_intake import cron_job as bluesky_intake_cron
from app.jobs.canada_corporations_intake import cron_job as canada_corporations_intake_cron
from app.jobs.collect_company_people import (
    JOB_MAX_TRIES,
    JOB_TIMEOUT_SECONDS,
    collect_company_people,
    recover_people_runs,
)
from app.jobs.collect_company_people import JOB_NAME as PEOPLE_JOB_NAME
from app.jobs.collect_company_people import SWEEP_INTERVAL_MINUTES as PEOPLE_SWEEP_MINUTES
from app.jobs.collect_company_signals import (
    SWEEP_INTERVAL_MINUTES,
    collect_company_signals,
    recover_signal_runs,
)
from app.jobs.discover_companies import JOB_TIMEOUT_SECONDS as DISCOVERY_JOB_TIMEOUT_SECONDS
from app.jobs.discover_companies import SWEEP_INTERVAL_MINUTES as DISCOVERY_SWEEP_MINUTES
from app.jobs.discover_companies import discover_companies, recover_discovery_runs
from app.jobs.github_org_intake import cron_job as github_org_intake_cron
from app.jobs.hn_intake import cron_job as hn_intake_cron
from app.jobs.hn_job_intake import cron_job as hn_job_intake_cron
from app.jobs.ireland_cro_intake import cron_job as ireland_cro_intake_cron
from app.jobs.job_description_retention import cron_job as job_description_retention_cron
from app.jobs.nl_ind_intake import cron_job as nl_ind_intake_cron
from app.jobs.portfolio_intake import cron_job as portfolio_intake_cron
from app.jobs.refresh_funding_index import cron_job as refresh_funding_index_cron
from app.jobs.refresh_job_index import cron_job as refresh_job_index_cron
from app.jobs.refresh_uk_sponsor_register import cron_job as refresh_uk_sponsor_register_cron
from app.jobs.research_company import JOB_MAX_TRIES as RESEARCH_JOB_MAX_TRIES
from app.jobs.research_company import JOB_TIMEOUT_SECONDS as RESEARCH_JOB_TIMEOUT_SECONDS
from app.jobs.research_company import SWEEP_INTERVAL_MINUTES as RESEARCH_SWEEP_MINUTES
from app.jobs.research_company import recover_research_runs, research_company
from app.jobs.sec_edgar_intake import cron_job as sec_edgar_intake_cron
from app.jobs.singapore_acra_intake import cron_job as singapore_acra_intake_cron
from app.jobs.uk_companies_house_intake import cron_job as uk_companies_house_intake_cron


def _observe_job(job):
    """Report unhandled job errors without interfering with ARQ retries."""

    @wraps(job)
    async def observed(ctx: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await job(ctx, *args, **kwargs)
        except Exception as exc:
            capture_exception(exc)
            raise

    return observed


def _observe_cron(job):
    job.coroutine = _observe_job(job.coroutine)
    return job


async def _on_startup(ctx: dict[str, Any]) -> None:
    configure_logging()
    init_observability()


class WorkerSettings:
    functions = [
        func(
            _observe_job(research_company),
            timeout=RESEARCH_JOB_TIMEOUT_SECONDS,
            max_tries=RESEARCH_JOB_MAX_TRIES,
        ),
        _observe_job(collect_company_signals),
        # Company discovery: re-checks COMPANY_DISCOVERY_ENABLED itself.
        func(_observe_job(discover_companies), timeout=DISCOVERY_JOB_TIMEOUT_SECONDS, max_tries=2),
        # People runs (PR #8): retries belong to the run's claim, not arq.
        func(
            _observe_job(collect_company_people),
            name=PEOPLE_JOB_NAME,
            timeout=JOB_TIMEOUT_SECONDS,
            max_tries=JOB_MAX_TRIES,
        ),
    ]
    # Signal-run recovery: abandons runs whose workers kept dying and
    # re-enqueues stalled ones. Harmless while collection is disabled - a
    # re-enqueued run then just fails with `collection_disabled`.
    # People-run recovery only re-offers runs that already exist (created
    # by the authenticated route), and returns at once while people
    # collection is disabled. Neither cron starts a collection on its own.
    cron_jobs = [
        _observe_cron(
            cron(
                recover_signal_runs,
                minute=set(range(0, 60, SWEEP_INTERVAL_MINUTES)),
                run_at_startup=False,
            )
        ),
        _observe_cron(
            cron(
                recover_people_runs,
                minute=set(range(0, 60, PEOPLE_SWEEP_MINUTES)),
                run_at_startup=False,
            )
        ),
        # Research recovery re-offers runs whose lease expired (bounded by
        # MAX_ATTEMPTS claims) and fails exhausted or lost ones. It acts on
        # every run in its database: never run it against a database whose
        # runs are not meant to be retried.
        _observe_cron(
            cron(
                recover_research_runs,
                minute=set(range(0, 60, RESEARCH_SWEEP_MINUTES)),
                run_at_startup=False,
            )
        ),
        _observe_cron(
            cron(
                recover_discovery_runs,
                minute=set(range(1, 60, DISCOVERY_SWEEP_MINUTES)),
                run_at_startup=False,
            )
        ),
        # Hacker News hiring intake: does nothing unless HN_INTAKE_ENABLED.
        # Its fixed job id keeps it to one run at a time across workers.
        _observe_cron(hn_intake_cron()),
        _observe_cron(hn_job_intake_cron()),
        _observe_cron(refresh_funding_index_cron()),
        _observe_cron(portfolio_intake_cron()),
        # Job index refresh: does nothing unless JOB_INDEX_REFRESH_ENABLED.
        _observe_cron(refresh_job_index_cron()),
        _observe_cron(job_description_retention_cron()),
        # UK sponsor register: does nothing unless UK_SPONSOR_REGISTER_ENABLED.
        _observe_cron(refresh_uk_sponsor_register_cron()),
        # Company registers and Bluesky: each does nothing unless its
        # *_INTAKE_ENABLED flag is on.
        _observe_cron(sec_edgar_intake_cron()),
        _observe_cron(ireland_cro_intake_cron()),
        _observe_cron(singapore_acra_intake_cron()),
        _observe_cron(canada_corporations_intake_cron()),
        _observe_cron(bluesky_intake_cron()),
        _observe_cron(uk_companies_house_intake_cron()),
        _observe_cron(github_org_intake_cron()),
        _observe_cron(nl_ind_intake_cron()),
    ]
    on_startup = _on_startup
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    queue_name = settings.arq_queue_name
    health_check_interval = 60
