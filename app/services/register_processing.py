"""Turns register leads into company domains, then starts research on them.

The domain comes from a name search and a look at the site itself; it is
never built from the name. A lead with no verified domain is closed with no
domain. A search that may succeed later leaves the lead unprocessed. This
service never touches Postgres: the caller passes `mark` and `research`."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from app.ats.normalize import html_to_text
from app.core.logging import exception_fields
from app.discovery.company_candidates import name_domains_from_hits, resolution_query
from app.discovery.register_domain import is_parked, page_names_company, rank_domains
from app.domain.budget import JobBoardBudget, JobBoardBudgetExceededError
from app.domain.job_board import JobBoardPolicy
from app.domain.olostep import OlostepAuthError, OlostepError, SearchHit
from app.domain.register_processing import (
    Lead,
    LeadOutcome,
    RegisterProcessingPolicy,
    SearchUnavailableError,
)
from app.net.fetcher import FetchError, SafeFetcher

logger = logging.getLogger(__name__)

Mark = Callable[[Lead, str | None], Awaitable[None]]
Research = Callable[[Lead, str], Awaitable[None]]
_HTML = ("text/html", "application/xhtml+xml")
_PAGE_CHARS = 20_000


class Search(Protocol):
    async def search(self, query: str) -> list[SearchHit]: ...


@dataclass
class ProcessingOutcome:
    counts: dict[str, int] = field(default_factory=dict)

    def add(self, outcome: LeadOutcome) -> None:
        self.counts[outcome.value] = self.counts.get(outcome.value, 0) + 1


async def run(
    leads: list[Lead],
    *,
    search: Search,
    fetcher: SafeFetcher,
    fetch_policy: JobBoardPolicy,
    policy: RegisterProcessingPolicy,
    mark: Mark,
    research: Research,
) -> ProcessingOutcome:
    outcome = ProcessingOutcome()
    for lead in leads:
        try:
            result = await _process(
                lead,
                search=search,
                fetcher=fetcher,
                fetch_policy=fetch_policy,
                policy=policy,
                mark=mark,
                research=research,
            )
        except OlostepAuthError:
            logger.error("register_processing.search_auth_failed")
            break
        except Exception as exc:  # noqa: BLE001 - one lead never stops the batch
            logger.warning(
                "register_processing.lead_failed",
                extra={"extra_fields": {"lead_id": str(lead.id), **exception_fields(exc)}},
            )
            result = LeadOutcome.RETRY_LATER
        outcome.add(result)
    return outcome


async def _process(
    lead: Lead,
    *,
    search: Search,
    fetcher: SafeFetcher,
    fetch_policy: JobBoardPolicy,
    policy: RegisterProcessingPolicy,
    mark: Mark,
    research: Research,
) -> LeadOutcome:
    domain = lead.domain
    if domain is None:
        try:
            domain = await resolve_domain(
                lead, search=search, fetcher=fetcher, fetch_policy=fetch_policy, policy=policy
            )
        except SearchUnavailableError:
            return LeadOutcome.RETRY_LATER
    if domain is None:
        await mark(lead, None)
        return LeadOutcome.NO_DOMAIN
    if policy.skip_research:
        await mark(lead, domain)
        return LeadOutcome.DOMAIN_FOUND
    # Research first: if it cannot start, the lead is retried, not closed.
    await research(lead, domain)
    await mark(lead, domain)
    return LeadOutcome.RESEARCH_STARTED


async def resolve_domain(
    lead: Lead,
    *,
    search: Search,
    fetcher: SafeFetcher,
    fetch_policy: JobBoardPolicy,
    policy: RegisterProcessingPolicy,
) -> str | None:
    try:
        hits = await search.search(resolution_query(lead.name))
    except OlostepAuthError:
        raise
    except OlostepError:
        raise SearchUnavailableError from None
    candidates = rank_domains(name_domains_from_hits(lead.name, hits), lead.country)
    for domain in candidates[: policy.max_candidates]:
        if await _verified(lead.name, domain, fetcher, fetch_policy):
            return domain
    return None


async def _verified(
    name: str, domain: str, fetcher: SafeFetcher, fetch_policy: JobBoardPolicy
) -> bool:
    """The home page loads, is not a parked page, and names the company."""
    try:
        response = await fetcher.fetch(
            f"https://{domain}/",
            budget=JobBoardBudget(fetch_policy),
            accept_content_types=_HTML,
            allowed_hosts=frozenset({domain, f"www.{domain}"}),
        )
    except (FetchError, JobBoardBudgetExceededError):
        return False
    if not response.is_success:
        return False
    text = html_to_text(response.body.decode("utf-8", errors="replace"), max_chars=_PAGE_CHARS)
    if not text:
        return False
    return not is_parked(text) and page_names_company(name, text)
