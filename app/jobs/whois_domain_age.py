"""Weekly cron: WHOIS domain age (WhoisFreaks) for register leads with a
domain. Does nothing unless WHOIS_DOMAIN_AGE_ENABLED and a key is set,
re-checked on every run. At most WHOIS_DOMAIN_AGE_PER_RUN lookups (default
10), and never the last 20 credits. The key is never logged."""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from arq.cron import CronJob, cron

from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import api_quota as quota_db
from app.db import register_discoveries as register_db
from app.discovery.whoisfreaks import DomainAge
from app.domain.api_quota import QuotaRule
from app.jobs.register_common import API_POLICY
from app.net.fetcher import SafeFetcher
from app.services import whois_domain_age

logger = logging.getLogger(__name__)

JOB_ID = "whois-domain-age"
JOB_TIMEOUT_SECONDS = 300
# WhoisFreaks gives 500 free credits once; the ledger stops at 480 so a
# reserve is left even if the remote usage check is unavailable.
QUOTAS = (QuotaRule(480, "total"),)


async def whois_domain_age_job(ctx: dict[str, Any]) -> None:
    if not settings.whois_domain_age_enabled:
        return
    key = settings.whoisfreaks_api_key.get_secret_value()
    if not key:
        logger.warning("whois_domain_age.no_api_key")
        return
    cap = settings.whois_domain_age_per_run
    async with async_session_factory() as db:
        leads = await register_db.leads_missing_domain_age(db, cap)
    ids = {domain: lead_id for lead_id, domain in leads}

    async def save(age: DomainAge) -> None:
        async with async_session_factory() as db:
            await register_db.set_domain_age(
                db,
                ids[age.domain],
                {
                    "domain_created_on": age.created_on.isoformat() if age.created_on else "",
                    "domain_expires_on": age.expires_on.isoformat() if age.expires_on else None,
                    "domain_registrar": age.registrar,
                },
            )
            await db.commit()

    async def spend() -> bool:
        async with async_session_factory() as db:
            return await quota_db.try_spend(
                db, source="whoisfreaks", rules=QUOTAS, today=datetime.now(UTC).date()
            )

    fetcher = SafeFetcher(API_POLICY)
    try:
        outcome = await whois_domain_age.run(
            fetcher=fetcher,
            policy=API_POLICY,
            api_key=key,
            domains=list(ids),
            save=save,
            cap=cap,
            spend=spend,
        )
    finally:
        await fetcher.aclose()
    logger.info("whois_domain_age.done", extra={"extra_fields": asdict(outcome)})


def cron_job() -> CronJob:
    return cron(
        whois_domain_age_job,
        weekday={2},  # Wednesday
        hour={1},
        minute={20},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
