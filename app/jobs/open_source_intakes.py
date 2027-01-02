"""Cron jobs for the free, keyless open-data sources
(app/discovery/open_sources/), one per source. Each does nothing unless its
`<source>_intake_enabled` flag is set, re-checked on every run, and has a
fixed job id so it runs one at a time across workers. Every write is an
`ON CONFLICT DO NOTHING` insert into register_discoveries, so a repeated
run only skips what it already stored.

Schedules avoid the existing intakes (03:00-06:30 on days 2-6 and Sun/Mon).
Times are in the worker's timezone."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from arq.cron import CronJob, cron
from arq.typing import WorkerCoroutine
from pydantic import SecretStr

from app.core import intake_log
from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import api_quota as quota_db
from app.discovery import open_sources
from app.discovery.open_sources import insee_sirene, job_feeds
from app.domain.job_board import JobBoardPolicy
from app.domain.open_sources import OpenSource
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import open_source_intake

logger = logging.getLogger(__name__)

# Bulk downloads (Estonia ~19 MB, CORDIS ~38 MB, yc-oss ~11 MB zip/JSON).
BULK_POLICY: JobBoardPolicy = replace(
    API_POLICY,
    read_timeout_seconds=120.0,
    max_response_bytes=96 * 1024 * 1024,
    max_decompressed_bytes=160 * 1024 * 1024,
)


@dataclass(frozen=True)
class Schedule:
    spec: OpenSource
    job_id: str
    timeout_seconds: int
    when: dict[str, Any] = field(default_factory=dict)
    policy: JobBoardPolicy = API_POLICY
    # Auth headers for a keyed source, or {} when its key is not set (the
    # run is then skipped with a warning).
    headers: Callable[[], dict[str, str]] | None = None

    @property
    def flag(self) -> str:
        return f"{self.spec.source}_intake_enabled"


def _key_header(key: SecretStr, header: str) -> dict[str, str]:
    value = key.get_secret_value()
    return {header: value} if value else {}


SCHEDULES: tuple[Schedule, ...] = (
    # Daily
    Schedule(open_sources.GLEIF_LEI, "gleif-lei-intake", 600, {"hour": {1}, "minute": {50}}),
    # Weekly (arq weekday: 0 = Monday)
    Schedule(
        open_sources.NORWAY_BRREG,
        "norway-brreg-intake",
        600,
        {"weekday": {2}, "hour": {2}, "minute": {10}},
    ),
    Schedule(
        open_sources.FINLAND_PRH,
        "finland-prh-intake",
        600,
        {"weekday": {2}, "hour": {2}, "minute": {40}},
    ),
    Schedule(
        open_sources.US_USASPENDING,
        "us-usaspending-intake",
        600,
        {"weekday": {3}, "hour": {2}, "minute": {10}},
    ),
    Schedule(
        open_sources.EU_TED, "eu-ted-intake", 600, {"weekday": {4}, "hour": {2}, "minute": {40}}
    ),
    # France from INSEE's official API (keyed; 30 requests/min, 2 per run).
    Schedule(
        open_sources.FRANCE_INSEE,
        "france-sirene-intake",
        600,
        {"weekday": {1}, "hour": {2}, "minute": {10}},
        headers=lambda: _key_header(settings.insee_sirene_api_key, insee_sirene.KEY_HEADER),
    ),
    # NOTE: data.gov.il's robots.txt says "Disallow: /api/" although the API is
    # documented for programmatic use. Keep this flag off until that is decided.
    Schedule(
        open_sources.ISRAEL_COMPANIES,
        "israel-companies-intake",
        300,
        {"weekday": {1}, "hour": {2}, "minute": {40}},
    ),
    Schedule(
        open_sources.ATS_BOARD_LIST,
        "ats-board-list-intake",
        300,
        {"weekday": {1}, "hour": {1}, "minute": {10}},
    ),
    Schedule(
        open_sources.INNOVATE_UK_GRANTS,
        "innovate-uk-intake",
        600,
        {"weekday": {1}, "hour": {0}, "minute": {40}},
    ),
    Schedule(
        open_sources.NIH_SMALL_BUSINESS,
        "nih-reporter-intake",
        600,
        {"weekday": {3}, "hour": {2}, "minute": {40}},
    ),
    # Founder and people sources (no key).
    Schedule(
        open_sources.WIKIDATA_FOUNDERS,
        "wikidata-founders-intake",
        300,
        {"weekday": {5}, "hour": {1}, "minute": {10}},
    ),
    # Remotive asks for at most ~4 requests a day; one run a day uses one.
    Schedule(
        open_sources.REMOTIVE_JOBS, "remotive-jobs-intake", 300, {"hour": {8}, "minute": {10}}
    ),
    Schedule(
        open_sources.REMOTEOK_JOBS, "remoteok-jobs-intake", 300, {"hour": {8}, "minute": {40}}
    ),
    # 33 category pages, 3 s apart, at most 60 requests a day.
    Schedule(
        open_sources.JOBBOARD_DEUTSCHLAND,
        "jobboard-deutschland-intake",
        600,
        {"hour": {11}, "minute": {10}},
    ),
    # Free job feeds: one run a day each, 20 minutes apart.
    Schedule(job_feeds.JOBTECH_SE, "jobtech-se-intake", 600, {"hour": {12}, "minute": {10}}),
    Schedule(
        job_feeds.WEWORKREMOTELY, "weworkremotely-intake", 600, {"hour": {12}, "minute": {30}}
    ),
    Schedule(job_feeds.HIMALAYAS, "himalayas-intake", 600, {"hour": {12}, "minute": {50}}),
    Schedule(job_feeds.JOBICY, "jobicy-intake", 600, {"hour": {13}, "minute": {10}}),
    Schedule(job_feeds.WORKINGNOMADS, "workingnomads-intake", 600, {"hour": {13}, "minute": {30}}),
    Schedule(job_feeds.MYJOBMAG, "myjobmag-intake", 600, {"hour": {13}, "minute": {50}}),
    Schedule(job_feeds.NODESK, "nodesk-intake", 600, {"hour": {14}, "minute": {10}}),
    Schedule(job_feeds.LANDINGJOBS, "landingjobs-intake", 600, {"hour": {14}, "minute": {30}}),
    Schedule(
        open_sources.EIC_ACCELERATOR,
        "eic-accelerator-intake",
        900,
        {"day": {10}, "hour": {4}, "minute": {0}},
        BULK_POLICY,
    ),
    Schedule(
        open_sources.CZECH_ARES, "czech-ares-intake", 1200, {"day": {7}, "hour": {4}, "minute": {0}}
    ),
    Schedule(
        open_sources.ESTONIA_ARIREGISTER,
        "estonia-ariregister-intake",
        900,
        {"day": {8}, "hour": {4}, "minute": {0}},
        BULK_POLICY,
    ),
    Schedule(
        open_sources.EU_CORDIS,
        "eu-cordis-intake",
        900,
        {"day": {9}, "hour": {4}, "minute": {0}},
        BULK_POLICY,
    ),
)


REGISTERS = "Company registers"
JOB_FEEDS = "Jobs"
# How the admin panel names each source; RegisterSource has the keys.
LABELS = {
    "gleif_lei": "GLEIF company ids",
    "norway_brreg": "Norway Brreg",
    "finland_prh": "Finland PRH",
    "us_usaspending": "USAspending awards",
    "eu_ted": "EU TED tenders",
    "france_sirene": "France Sirene",
    "israel_companies": "Israel companies",
    "ats_board_list": "Public job board list",
    "innovate_uk": "Innovate UK grants",
    "nih_reporter": "US NIH grants",
    "wikidata_founders": "Wikidata founders",
    "remotive_jobs": "Remotive",
    "remoteok_jobs": "Remote OK",
    "jobboard_deutschland": "Jobboard Deutschland",
    "jobtech_se": "JobTech Sweden",
    "weworkremotely": "We Work Remotely",
    "workingnomads": "Working Nomads",
    "myjobmag": "MyJobMag",
    "nodesk": "NoDesk",
    "landingjobs": "Landing.jobs",
    "eic_accelerator": "EIC Accelerator",
    "czech_ares": "Czech ARES",
    "estonia_ariregister": "Estonia e-Business Register",
    "eu_cordis": "EU CORDIS projects",
}
JOB_SOURCES = {
    "ats_board_list",
    "remotive_jobs",
    "remoteok_jobs",
    "jobboard_deutschland",
    "jobtech_se",
    "weworkremotely",
    "himalayas",
    "jobicy",
    "workingnomads",
    "myjobmag",
    "nodesk",
    "landingjobs",
}


def make_job(schedule: Schedule) -> WorkerCoroutine:
    async def job(ctx: dict[str, Any]) -> None:
        if not getattr(settings, schedule.flag):
            return
        headers: dict[str, str] | None = None
        if schedule.headers is not None:
            headers = schedule.headers()
            if not headers:
                logger.warning(
                    "open_source_intake.no_api_key",
                    extra={"extra_fields": {"source": schedule.spec.source}},
                )
                intake_log.report(reason=intake_log.MISSING_KEY)
                return
        spec = schedule.spec

        async def spend() -> bool:
            async with async_session_factory() as db:
                return await quota_db.try_spend(
                    db, source=spec.source, rules=spec.quotas, today=datetime.now(UTC).date()
                )

        fetcher = SafeFetcher(schedule.policy, extra_headers=headers)
        try:
            outcome = await open_source_intake.run(
                spec,
                fetcher=fetcher,
                policy=schedule.policy,
                store=store_entries,
                spend=spend if spec.quotas else None,
            )
        finally:
            await fetcher.aclose()
        log_outcome(f"{schedule.spec.source}_intake.done", outcome)

    # arq names a cron after its coroutine; each source needs its own name.
    job.__name__ = job.__qualname__ = f"{schedule.spec.source}_intake_job"
    source = schedule.spec.source
    return tracked(
        source,
        label=LABELS.get(source, source.replace("_", " ").capitalize()),
        group=JOB_FEEDS if source in JOB_SOURCES else REGISTERS,
        flag=schedule.flag,
    )(job)


def cron_jobs() -> list[CronJob]:
    return [
        cron(
            make_job(s),
            name=f"cron:{s.spec.source}_intake",
            run_at_startup=False,
            unique=True,
            job_id=s.job_id,
            timeout=s.timeout_seconds,
            **s.when,
        )
        for s in SCHEDULES
    ]
