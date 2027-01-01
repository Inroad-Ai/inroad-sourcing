"""Cron every 15 minutes: one short Bluesky Jetstream batch. Does nothing
unless BLUESKY_INTAKE_ENABLED, re-checked on every run. The leads and the
cursor are saved in one transaction, so a failed batch is read again."""

from __future__ import annotations

import logging
from typing import Any

from arq.cron import CronJob, cron

from app.core import intake_log
from app.core.database import async_session_factory
from app.core.logging import exception_fields
from app.core.settings import settings
from app.db import bluesky_state
from app.db import register_discoveries as register_db
from app.domain.register_discovery import RegisterEntry
from app.jobs.intake_runs import failure_code, tracked
from app.services import bluesky_intake

logger = logging.getLogger(__name__)

JOB_ID = "bluesky-intake"
JOB_TIMEOUT_SECONDS = 240


@tracked("bluesky", label="Bluesky", group="Social", flag="bluesky_intake_enabled")
async def bluesky_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.bluesky_intake_enabled:
        return
    async with async_session_factory() as db:
        cursor = await bluesky_state.get_cursor(db)

        async def store(entries: list[RegisterEntry]) -> int:
            return await register_db.insert_batch(db, entries)

        try:
            outcome = await bluesky_intake.run(cursor=cursor, store=store)
        except Exception as exc:
            await db.rollback()
            logger.warning("bluesky_intake.failed", extra={"extra_fields": exception_fields(exc)})
            intake_log.report(reason=failure_code(exc))
            return
        if outcome.cursor is not None:
            await bluesky_state.save_cursor(db, outcome.cursor)
        await db.commit()
    intake_log.report(read=outcome.events, found=outcome.hiring, stored=outcome.stored)
    logger.info(
        "bluesky_intake.done",
        extra={
            "extra_fields": {
                "events": outcome.events,
                "hiring": outcome.hiring,
                "stored": outcome.stored,
            }
        },
    )


def cron_job() -> CronJob:
    return cron(
        bluesky_intake_job,
        minute={0, 15, 30, 45},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
