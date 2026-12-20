"""Cron: finds domains for register leads and starts research on them. Does
nothing unless REGISTER_PROCESSING_ENABLED and OLOSTEP_API_KEY are set,
re-checked on every run. The fixed job id keeps one run at a time, so the
claimed rows need no lock while the slow work runs."""

from __future__ import annotations

import logging
from typing import Any

from arq.cron import CronJob, cron

from app.core.database import async_session_factory
from app.core.logging import exception_fields
from app.core.olostep_gate import olostep_gate
from app.core.service_auth import ServiceCaller, ServiceScope
from app.core.settings import settings
from app.db import register_discoveries as register_db
from app.domain.olostep import OlostepCallBudget
from app.domain.register_processing import DEFAULT_PROCESSING_POLICY, Lead
from app.jobs.register_common import API_POLICY
from app.net.fetcher import SafeFetcher
from app.net.olostep import OlostepClient
from app.services import register_processing
from app.services.research_run import start_research_run

logger = logging.getLogger(__name__)

JOB_ID = "register-processing"
JOB_TIMEOUT_SECONDS = 1500
CALLER = ServiceCaller(service="register-processing", scope=ServiceScope.RESEARCH_COLLECT)


async def process_register_leads(ctx: dict[str, Any]) -> None:
    if not settings.register_processing_enabled:
        return
    key = settings.olostep_api_key.get_secret_value()
    if not key:
        logger.warning("register_processing.no_search_key")
        return
    policy = DEFAULT_PROCESSING_POLICY
    async with async_session_factory() as db:
        rows = await register_db.claim_unprocessed_any(db, policy.batch_size)
        leads = [
            Lead(id=r.id, name=r.company_name, country=r.country, domain=r.domain) for r in rows
        ]
        await db.commit()
    if not leads:
        return

    async def mark(lead: Lead, domain: str | None) -> None:
        async with async_session_factory() as db:
            await register_db.mark_processed(db, lead.id, domain)
            await db.commit()

    async def research(lead: Lead, domain: str) -> None:
        async with async_session_factory() as db:
            await start_research_run(
                db,
                caller=CALLER,
                domain=domain,
                request_id=f"register:{lead.id}",
                max_age_seconds=policy.research_max_age_seconds,
                redis=ctx.get("redis"),
            )

    client = OlostepClient(
        api_key=key,
        base_url=settings.olostep_base_url,
        budget=OlostepCallBudget(len(leads)),
        timeout_seconds=settings.olostep_timeout_seconds,
        gate=olostep_gate(ctx.get("redis")),
    )
    fetcher = SafeFetcher(API_POLICY)
    try:
        outcome = await register_processing.run(
            leads,
            search=client,
            fetcher=fetcher,
            fetch_policy=API_POLICY,
            policy=policy,
            mark=mark,
            research=research,
        )
    except Exception as exc:  # noqa: BLE001 - unmarked leads are claimed again next run
        logger.error("register_processing.failed", extra={"extra_fields": exception_fields(exc)})
        return
    finally:
        await client.aclose()
        await fetcher.aclose()
    logger.info("register_processing.done", extra={"extra_fields": outcome.counts})


def cron_job() -> CronJob:
    return cron(
        process_register_leads,
        minute={0, 30},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
