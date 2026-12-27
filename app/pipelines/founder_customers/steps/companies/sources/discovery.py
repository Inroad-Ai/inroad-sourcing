"""Company discovery (the one the job matcher uses), unchanged, as a source:
companies hiring the roles a need brings, each proven by an open posting on
its own job board."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from app.domain.company_discovery import Candidate, DiscoveryRequest, DiscoveryResult
from app.pipelines.founder_customers.core.searches import JOB_BOARDS
from app.pipelines.founder_customers.shared.job_titles import is_general_role, shares_topic
from app.pipelines.founder_customers.shared.text import domain_of
from app.pipelines.founder_customers.steps.companies.leads import (
    COMPANY_DISCOVERY,
    ROLE,
    ROLE_WORD,
    Lead,
    LeadProof,
    words_close,
)
from app.pipelines.founder_customers.steps.companies.sources.base import CompanyType, LeadContext
from app.utils.countries import country_name

logger = logging.getLogger(__name__)

MAX_ROLES = 4
MAX_SKILLS = 6


class DiscoveryRunner(Protocol):
    async def run(self, request: DiscoveryRequest) -> DiscoveryResult: ...

    def usage(self) -> dict[str, int]: ...


def _round_robin(lists: list[list[str]], limit: int) -> list[str]:
    picked: list[str] = []
    seen: set[str] = set()
    for i in range(max((len(x) for x in lists), default=0)):
        for items in lists:
            if i < len(items) and items[i].casefold() not in seen:
                seen.add(items[i].casefold())
                picked.append(items[i])
    return picked[:limit]


def discovery_request(context: LeadContext, exclude: list[str]) -> DiscoveryRequest | None:
    """Roles from every company type, in turn; their tech terms as skills."""
    roles = _round_robin([t.plan.hiring_roles for t in context.types], MAX_ROLES)
    if not roles:
        return None
    where = context.brief.where
    locations: tuple[str, ...] = ()
    if where.cities:
        country = country_name(where.countries[0]) if where.countries else None
        locations = (where.cities[0], country) if country else (where.cities[0],)
    elif where.countries:
        name = country_name(where.countries[0])
        locations = (name,) if name else ()
    return DiscoveryRequest(
        roles=tuple(roles),
        keywords=tuple(_round_robin([t.plan.tech_terms for t in context.types], MAX_SKILLS)),
        locations=locations,
        max_candidates=context.policy.max_discovery_candidates,
        exclude_domains=tuple(exclude),
    )


def _type_for(candidate: Candidate, types: list[CompanyType]) -> tuple[str, str, str] | None:
    """(type id, what it matched, how) for the type whose role the posting is
    for. A title that fits the role matches it. One that only shares a word
    about the work with a role matches under its own real title, for less.
    Anything else is not a match at all: nothing here names a role the post
    does not fit."""
    title = candidate.posting.title if candidate.posting else " ".join(candidate.role_titles)
    if not title or is_general_role(title):
        return None
    for company_type in types:
        for role in company_type.plan.hiring_roles:
            if words_close(role, title):
                return company_type.id, role, ROLE
    for company_type in types:
        if any(shares_topic(title, role) for role in company_type.plan.hiring_roles):
            return company_type.id, title, ROLE_WORD
    return None


class DiscoveryLeads:
    name = COMPANY_DISCOVERY

    def __init__(self, runner: DiscoveryRunner | None, exclude: list[str] | None = None) -> None:
        self._runner = runner
        self._exclude = exclude or []
        self.failed = False

    async def find(self, context: LeadContext) -> list[Lead]:
        if self._runner is None or not context.types or not context.plan.is_on(JOB_BOARDS):
            return []
        competitors = await context.competitors()
        competitor_domains = (domain_of(c.website) for c in competitors)
        exclude = [*self._exclude, *(d for d in competitor_domains if d)]
        request = discovery_request(context, exclude)
        if request is None:
            return []
        try:
            async with asyncio.timeout(context.policy.discovery_seconds):
                result = await self._runner.run(request)
        except Exception as exc:  # noqa: BLE001 - discovery failing costs only its leads
            self.failed = True
            logger.warning(
                "customer_search.discovery_failed",
                extra={"extra_fields": {"error": type(exc).__name__}},
            )
            return []
        leads: list[Lead] = []
        for candidate in result.candidates:
            if not candidate.domain:
                continue
            found = _type_for(candidate, context.types)
            if found is None:
                continue
            type_id, role, kind = found
            posting = candidate.posting
            url = (posting.source_url if posting else None) or candidate.proof_url
            proof = None
            if url:
                proof = LeadProof(
                    quote=posting.title if posting else role,
                    url=url,
                    date=posting.posted_at.date().isoformat()
                    if posting and posting.posted_at
                    else None,
                )
            leads.append(
                Lead(
                    COMPANY_DISCOVERY,
                    type_id,
                    candidate.company_name,
                    candidate.domain,
                    role,
                    kind,
                    proof,
                )
            )
        return leads
