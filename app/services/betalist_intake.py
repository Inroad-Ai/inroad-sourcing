"""Daily BetaList intake: reads the new launches from the home page, then asks
each startup's /visit link where it points. The redirect target is read and
refused, so the startup's own site is never contacted. Requests are capped and
spaced out; there is no API key."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from app.discovery import betalist
from app.domain.budget import JobBoardBudget, JobBoardBudgetExceededError
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource, company_host
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import IntakeOutcome, Sleep, Store

logger = logging.getLogger(__name__)

VISIT_DELAY_SECONDS = 2.0
MAX_VISITS = 40
Known = Callable[[list[str]], Awaitable[set[str]]]


def to_entry(startup: betalist.BetalistStartup, domain: str | None) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.BETALIST,
        external_id=startup.slug,
        company_name=startup.name,
        country="unknown",
        raw_data={
            "tagline": startup.tagline,
            "betalist_url": f"https://{betalist.BETALIST_HOST}/startups/{startup.slug}",
        },
        domain=domain,
    )


def domain_from_location(location: str) -> str | None:
    """The startup's host, or None for a BetaList page or a non-company site."""
    if betalist.is_betalist_url(location):
        return None
    return company_host(location)


async def _visit(
    fetcher: SafeFetcher, budget: JobBoardBudget, slug: str
) -> tuple[bool, str | None]:
    """(reached, target). The redirect is refused on purpose, which the
    fetcher reports as REDIRECT_REJECTED once the target is captured."""
    target: list[str] = []

    def capture(url: str) -> bool:
        target.append(url)
        return False

    try:
        await fetcher.fetch(
            betalist.visit_url(slug),
            budget=budget,
            allowed_hosts=frozenset({betalist.BETALIST_HOST}),
            allow_redirect=capture,
        )
    except FetchError:
        if not target:
            raise
    return bool(target), target[0] if target else None


async def run(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    store: Store,
    known: Known,
    sleep: Sleep = asyncio.sleep,
) -> IntakeOutcome:
    budget = JobBoardBudget(policy)
    requests = 1
    try:
        response = await fetcher.fetch(
            betalist.HOME_URL,
            budget=budget,
            allowed_hosts=frozenset({betalist.BETALIST_HOST}),
            accept_content_types=("text/html",),
        )
        if not response.is_success:
            raise betalist.BetalistParseError
        startups = betalist.parse_listing(response.body)
    except (FetchError, betalist.BetalistParseError, JobBoardBudgetExceededError) as exc:
        logger.warning(
            "betalist_intake.listing_failed", extra={"extra_fields": {"kind": type(exc).__name__}}
        )
        return IntakeOutcome(requests=1, failed=1)

    seen = await known([s.slug for s in startups])
    fresh = [s for s in startups if s.slug not in seen][:MAX_VISITS]
    found: list[RegisterEntry] = []
    failed = 0
    for startup in fresh:
        await sleep(VISIT_DELAY_SECONDS)
        requests += 1
        try:
            reached, location = await _visit(fetcher, budget, startup.slug)
        except JobBoardBudgetExceededError:
            requests -= 1
            failed += 1
            break
        except FetchError as exc:
            failed += 1
            logger.warning(
                "betalist_intake.visit_failed",
                extra={"extra_fields": {"kind": type(exc).__name__}},
            )
            continue
        if not reached:
            # A page, not a redirect: nothing to read, so retry on a later run.
            failed += 1
            continue
        found.append(to_entry(startup, domain_from_location(location or "")))
    stored = await store(found) if found else 0
    return IntakeOutcome(requests=requests, failed=failed, found=len(found), stored=stored)
