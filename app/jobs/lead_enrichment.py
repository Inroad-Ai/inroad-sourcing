"""Daily crons that add facts to register leads already stored, no key:
YC founders (company pages), HN hiring inboxes (company role addresses from
resolved "Who is hiring" posts) and RDAP domain age. Each does nothing
unless its flag is set, counts every request against its quota in the
ledger first, and marks a lead once tried so a bad one never blocks the rest."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from arq.cron import CronJob, cron

from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import api_quota as quota_db
from app.db import register_discoveries as register_db
from app.discovery import lead_enrichment as parse
from app.domain.api_quota import QuotaRule
from app.domain.budget import JobBoardBudget
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs.register_common import API_POLICY
from app.net.fetcher import FetchError, SafeFetcher

logger = logging.getLogger(__name__)

# YC asks for nothing specific; one page every 2 s and 150 a day is gentle.
YC_QUOTAS = (QuotaRule(150, "day"),)
# RDAP servers are run by each registry; 1 a second and 300 a day overall.
RDAP_QUOTAS = (QuotaRule(300, "day"),)
# The official HN API has no published limit; stay modest anyway.
HN_QUOTAS = (QuotaRule(500, "day"),)
HN_WINDOW = timedelta(days=45)


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _spender(name: str, rules: tuple[QuotaRule, ...]) -> Callable[[], Awaitable[bool]]:
    async def spend() -> bool:
        async with async_session_factory() as db:
            return await quota_db.try_spend(
                db, source=name, rules=rules, today=datetime.now(UTC).date()
            )

    return spend


async def _merge(lead_id: Any, facts: dict) -> None:
    async with async_session_factory() as db:
        await register_db.merge_raw_data(db, lead_id, facts)
        await db.commit()


async def _get(fetcher: SafeFetcher, url: str, host: str) -> bytes:
    response = await fetcher.fetch(
        url, budget=JobBoardBudget(API_POLICY), allowed_hosts=frozenset({host})
    )
    if not response.is_success:
        raise parse.EnrichmentParseError(f"status {response.status_code}")
    return response.body


async def yc_founders_job(ctx: dict[str, Any]) -> None:
    if not settings.yc_founders_enabled:
        return
    async with async_session_factory() as db:
        leads = await register_db.leads_missing(
            db, marker="yc_checked_on", source=RegisterSource.YC, limit=150
        )
    spend, done, failed = _spender("yc_company_pages", YC_QUOTAS), 0, 0
    fetcher = SafeFetcher(API_POLICY)
    try:
        for lead_id, slug, _ in leads:
            if not await spend():
                break
            try:
                page = await _get(fetcher, parse.yc_company_url(slug), parse.YC_HOST)
                facts = parse.parse_yc_company(page.decode("utf-8", errors="replace"))
            except FetchError:
                failed += 1  # transient: tried again on a later run
                continue
            except parse.EnrichmentParseError as exc:
                failed += 1
                facts = {"yc_error": str(exc)[:60]}
            await _merge(lead_id, {**facts, "yc_checked_on": _today()})
            done += 1
            await asyncio.sleep(2.0)
    finally:
        await fetcher.aclose()
    logger.info("yc_founders.done", extra={"extra_fields": {"done": done, "failed": failed}})


async def hn_hiring_contacts_job(ctx: dict[str, Any]) -> None:
    if not settings.hn_hiring_contacts_enabled:
        return
    async with async_session_factory() as db:
        posts = await register_db.resolved_hn_posts(
            db, since=datetime.now(UTC) - HN_WINDOW, limit=300
        )
    spend, stored, with_inbox = _spender("hn_items", HN_QUOTAS), 0, 0
    fetcher = SafeFetcher(API_POLICY)
    try:
        for post_url, domain in posts:
            item_id = parse.hn_item_id(post_url)
            if item_id is None:
                continue
            if not await spend():
                break
            try:
                body = await _get(fetcher, parse.hn_item_url(item_id), parse.HN_API_HOST)
                inboxes = parse.hiring_inboxes(body, domain)
            except (FetchError, parse.EnrichmentParseError):
                continue
            entry = RegisterEntry(
                source=RegisterSource.HN_HIRING_CONTACTS,
                external_id=domain,
                company_name=domain.split(".")[0],
                country="",
                industry_hint="hiring (HN Who is hiring)",
                raw_data={"hiring_emails": inboxes, "hn_post": post_url},
                domain=domain,
            )
            async with async_session_factory() as db:
                stored += await register_db.insert_batch(db, [entry])
                await db.commit()
            with_inbox += bool(inboxes)
            await asyncio.sleep(0.5)
    finally:
        await fetcher.aclose()
    logger.info(
        "hn_hiring_contacts.done",
        extra={"extra_fields": {"posts": len(posts), "stored": stored, "with_inbox": with_inbox}},
    )


async def rdap_domain_age_job(ctx: dict[str, Any]) -> None:
    if not settings.rdap_domain_age_enabled:
        return
    async with async_session_factory() as db:
        leads = await register_db.leads_missing(
            db, marker="rdap_checked_on", with_domain=True, limit=250
        )
    if not leads:
        return
    spend, done, failed = _spender("rdap", RDAP_QUOTAS), 0, 0
    fetcher = SafeFetcher(API_POLICY)
    try:
        if not await spend():
            return
        try:
            bases = parse.rdap_bases(await _get(fetcher, parse.RDAP_BOOTSTRAP_URL, parse.IANA_HOST))
        except (FetchError, parse.EnrichmentParseError) as exc:
            logger.warning(
                "rdap.bootstrap_failed", extra={"extra_fields": {"kind": type(exc).__name__}}
            )
            return
        for lead_id, _, domain in leads:
            if not domain:
                continue
            url = parse.rdap_url(domain, bases)
            if url is None:  # this TLD has no RDAP server; WhoisFreaks may cover it
                await _merge(lead_id, {"rdap_checked_on": _today(), "rdap": "no_server"})
                continue
            if not await spend():
                break
            try:
                registration = parse.parse_rdap(
                    await _get(fetcher, url, urlsplit(url).hostname or "")
                )
            except FetchError:
                failed += 1
                continue
            except parse.EnrichmentParseError:
                failed += 1
                await _merge(lead_id, {"rdap_checked_on": _today(), "rdap": "not_found"})
                continue
            facts: dict[str, Any] = {
                "rdap_checked_on": _today(),
                "domain_registrar": registration.registrar,
            }
            if registration.created_on:
                facts["domain_created_on"] = registration.created_on.isoformat()
            if registration.expires_on:
                facts["domain_expires_on"] = registration.expires_on.isoformat()
            await _merge(lead_id, facts)
            done += 1
            await asyncio.sleep(1.0)
    finally:
        await fetcher.aclose()
    logger.info("rdap_domain_age.done", extra={"extra_fields": {"done": done, "failed": failed}})


def cron_jobs() -> list[CronJob]:
    def job(fn: Any, job_id: str, hour: int, minute: int) -> CronJob:
        return cron(
            fn,
            hour={hour},
            minute={minute},
            run_at_startup=False,
            unique=True,
            job_id=job_id,
            timeout=900,
        )

    return [
        job(yc_founders_job, "yc-founders", 10, 10),
        job(rdap_domain_age_job, "rdap-domain-age", 10, 40),
        job(hn_hiring_contacts_job, "hn-hiring-contacts", 11, 10),
    ]
