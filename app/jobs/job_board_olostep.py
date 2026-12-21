"""Hourly cron: employers hiring on jobs.workinluxembourg.com (ADEM). The site is
a JavaScript app, so its public offers pages are rendered by Olostep. Does
nothing unless WORKINLUXEMBOURG_JOBS_ENABLED and OLOSTEP_API_KEY are set.

It runs only as far as there is new data: every hour it renders the first
page (newest offers) and compares each offer with the ones already seen
(kept in Redis). Nothing new: it stops after that one render. New offers:
it reads the next pages until a page has nothing new, or LU_PAGES is
reached. No daily cap (paid Olostep plan); the client's per-run budget is
the only ceiling."""

from __future__ import annotations

import logging
from typing import Any

from arq.cron import CronJob, cron

from app.core.database import async_session_factory
from app.core.olostep_gate import olostep_gate
from app.core.settings import settings
from app.db import register_discoveries as register_db
from app.discovery.open_sources import job_boards
from app.domain.olostep import OlostepCallBudget, OlostepError
from app.jobs.register_common import store_entries
from app.net.olostep import OlostepClient

logger = logging.getLogger(__name__)

JOB_ID = "workinluxembourg-jobs"
SEEN_KEY = "sourcing:workinluxembourg:seen_offers"
SEEN_TTL_SECONDS = 60 * 24 * 3600  # the set is dropped 60 days after its last new offer


async def _refresh(entries: list[Any]) -> int:
    async with async_session_factory() as db:
        return await register_db.refresh_raw_data(db, entries)


async def workinluxembourg_jobs_job(ctx: dict[str, Any]) -> None:
    if not settings.workinluxembourg_jobs_enabled:
        return
    key = settings.olostep_api_key.get_secret_value()
    if not key:
        logger.warning("workinluxembourg_jobs.no_olostep_key")
        return
    redis = ctx.get("redis")
    urls = job_boards.lu_offer_urls()
    client = OlostepClient(
        api_key=key,
        base_url=settings.olostep_base_url,
        budget=OlostepCallBudget(len(urls)),
        gate=olostep_gate(redis),
    )
    rendered = failed = 0
    new_offers: list[tuple[str, str, str, str]] = []
    seen_now: set[str] = set()  # offers already met in this run (pages shift as offers arrive)
    try:
        for url in urls:
            try:
                markdown = await client.scrape(url)
            except OlostepError as exc:
                failed += 1
                logger.warning(
                    "workinluxembourg_jobs.render_failed",
                    extra={"extra_fields": {"kind": type(exc).__name__}},
                )
                break  # an unread page cannot prove the rest is old
            rendered += 1
            offers = job_boards.lu_offers(markdown)
            prints = [job_boards.lu_offer_fingerprint(o) for o in offers]
            stored_seen = (
                await redis.smismember(SEEN_KEY, prints) if redis is not None and prints else []
            )
            fresh = [
                o
                for o, fp, known in zip(
                    offers, prints, stored_seen or [0] * len(offers), strict=True
                )
                if not known and fp not in seen_now
            ]
            seen_now.update(prints)
            new_offers.extend(fresh)
            if not fresh:
                break  # this page holds nothing new, so older pages hold nothing new
    finally:
        await client.aclose()
    entries = job_boards.lu_entries(new_offers)
    stored = await store_entries(entries) if entries else 0
    updated = await _refresh(entries) if entries else 0
    if redis is not None and new_offers:
        await redis.sadd(SEEN_KEY, *[job_boards.lu_offer_fingerprint(o) for o in new_offers])
        await redis.expire(SEEN_KEY, SEEN_TTL_SECONDS)
    logger.info(
        "workinluxembourg_jobs.done",
        extra={
            "extra_fields": {
                "rendered": rendered,
                "failed": failed,
                "new_offers": len(new_offers),
                "stored": stored,
                "updated": updated,
            }
        },
    )


def cron_job() -> CronJob:
    return cron(
        workinluxembourg_jobs_job,
        minute={40},  # every hour; a run with nothing new costs one render
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=600,
    )
