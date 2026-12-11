"""WHOIS domain age for register leads that already carry a source-provided
domain (WhoisFreaks). Checks the remaining credits first (a free call) and
never spends more than the run's cap or what is left, so the 500 one-time
free credits last. Never raises; the next run continues where this stopped."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.discovery import whoisfreaks
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import REQUEST_DELAY_SECONDS, Sleep

logger = logging.getLogger(__name__)

Save = Callable[[whoisfreaks.DomainAge], Awaitable[None]]
Spend = Callable[[], Awaitable[bool]]
# Keep a reserve so manual checks still work after the cron has run.
RESERVE_CREDITS = 20


@dataclass(frozen=True)
class AgeOutcome:
    remaining_before: int = 0
    looked_up: int = 0
    failed: int = 0
    saved: int = 0


async def run(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    api_key: str,
    domains: list[str],
    save: Save,
    cap: int,
    sleep: Sleep = asyncio.sleep,
    spend: Spend | None = None,
) -> AgeOutcome:
    budget = JobBoardBudget(policy)
    hosts = frozenset({whoisfreaks.WHOISFREAKS_HOST})
    try:
        usage = await fetcher.fetch(
            whoisfreaks.usage_url(api_key), budget=budget, allowed_hosts=hosts
        )
        remaining = whoisfreaks.parse_remaining_credits(usage.body) if usage.is_success else 0
    except (FetchError, whoisfreaks.WhoisParseError) as exc:
        logger.warning(
            "whois_domain_age.usage_failed", extra={"extra_fields": {"kind": type(exc).__name__}}
        )
        return AgeOutcome()
    allowed = min(cap, max(0, remaining - RESERVE_CREDITS))
    looked_up = failed = saved = 0
    for domain in domains[:allowed]:
        if spend is not None and not await spend():
            break  # the ledger's total for the free credits is used up
        if looked_up:
            await sleep(REQUEST_DELAY_SECONDS)
        looked_up += 1
        try:
            response = await fetcher.fetch(
                whoisfreaks.whois_url(domain, api_key), budget=budget, allowed_hosts=hosts
            )
            if not response.is_success:
                raise whoisfreaks.WhoisParseError(f"status {response.status_code}")
            age = whoisfreaks.parse_whois(response.body, domain)
        except (FetchError, whoisfreaks.WhoisParseError) as exc:
            failed += 1
            logger.warning(
                "whois_domain_age.lookup_failed",
                extra={"extra_fields": {"kind": type(exc).__name__}},
            )
            continue
        await save(age)
        saved += 1
    return AgeOutcome(remaining_before=remaining, looked_up=looked_up, failed=failed, saved=saved)
