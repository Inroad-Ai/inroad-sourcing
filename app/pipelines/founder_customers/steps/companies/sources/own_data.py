"""Sources in sourcing's own database, free to search: open job posts, Hacker
News hiring posts and YC/BetaList companies."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import exception_fields
from app.pipelines.founder_customers.core.searches import SAVED_DATA
from app.pipelines.founder_customers.db import company_leads as leads_db
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.schemas.customer_search import FoundCompetitor
from app.pipelines.founder_customers.shared.text import quote_of
from app.pipelines.founder_customers.steps.companies.leads import (
    BETALIST,
    COMPETITOR,
    HN_POSTS,
    JOB_POSTS,
    NEED,
    OWN_DATA,
    ROLE,
    YC,
    Lead,
    LeadProof,
    names_it,
    searchable_names,
    words_close,
)
from app.pipelines.founder_customers.steps.companies.sources.base import LeadContext

logger = logging.getLogger(__name__)

# Hacker News hiring posts older than this are not a current need.
HN_WINDOW_DAYS = 60


def _terms(
    context: LeadContext, competitors: list[FoundCompetitor], *, roles: bool
) -> list[tuple[str, str, str, bool]]:
    """(type id, match kind, text, exact) for every search. Competitor names
    are searched once, under the first type: naming a competitor isn't about
    one type."""
    terms: list[tuple[str, str, str, bool]] = []
    for company_type in context.types:
        words = company_type.plan.hiring_roles if roles else company_type.plan.need_phrases
        kind = ROLE if roles else NEED
        terms += [(company_type.id, kind, text, False) for text in words]
    names = searchable_names(c.name for c in competitors)
    terms += [(context.types[0].id, COMPETITOR, name, True) for name in names]
    return terms


def _matches(text: str, passage: str, *, exact: bool) -> bool:
    return names_it(text, passage) if exact else words_close(text, passage)


def _date(value) -> str | None:
    return value.date().isoformat() if isinstance(value, datetime) else None


class OwnDataSearch(Protocol):
    name: str

    async def find(self, db: AsyncSession, context: LeadContext) -> list[Lead]: ...


class OwnDataLeads:
    """Our own database's searches, one after another on one session: they
    are quick queries, and a session is never used by two at once."""

    name = OWN_DATA

    def __init__(self, sessions: Sessions, searches: Sequence[OwnDataSearch]) -> None:
        self._sessions = sessions
        self._searches = list(searches)
        self.failed = False

    async def find(self, context: LeadContext) -> list[Lead]:
        if not context.types or not context.plan.is_on(SAVED_DATA):
            return []
        await self._show_early(context)
        # Every search here may name a competitor; wait before a session is open.
        await context.competitors()
        found: list[Lead] = []
        try:
            async with self._sessions() as db:
                for search in self._searches:
                    found += await search.find(db, context)
        except SQLAlchemyError as exc:
            self.failed = True
            logger.warning(
                "customer_search.source_failed",
                extra={"extra_fields": {"source": self.name, **exception_fields(exc)}},
            )
        return found

    async def _show_early(self, context: LeadContext) -> None:
        """While the competitors are still being found, the searches that need
        no competitor name run once for the early list. The real pass runs them
        again with the names, so the result is the same as without this."""
        if context.show_early is None or context.competitors_known():
            return
        unnamed = replace(context, competitors=_no_competitors)
        found: list[Lead] = []
        try:
            async with self._sessions() as db:
                for search in self._searches:
                    if context.competitors_known():
                        return  # the real pass can run now
                    found += await search.find(db, unnamed)
                    await context.show_early(list(found))
        except Exception as exc:  # noqa: BLE001 - the real pass reports a failure
            logger.warning(
                "customer_search.early_source_failed",
                extra={"extra_fields": {"source": self.name, **exception_fields(exc)}},
            )


async def _no_competitors() -> list[FoundCompetitor]:
    return []


class JobPostLeads:
    """Open posts that write a need phrase (its words close together) or
    name a competitor."""

    name = JOB_POSTS

    async def find(self, db: AsyncSession, context: LeadContext) -> list[Lead]:
        policy = context.policy
        found: list[Lead] = []
        competitors = await context.competitors()
        for type_id, kind, text, exact in _terms(context, competitors, roles=False):
            rows = await leads_db.job_posts(
                db,
                term=text,
                exact=exact,
                countries=context.countries,
                limit=policy.max_leads_per_search,
            )
            for row in rows:
                if not _matches(text, row.quote, exact=exact):
                    continue
                found.append(
                    Lead(
                        source=JOB_POSTS,
                        type_id=type_id,
                        name=None,
                        domain=row.domain,
                        match=text,
                        match_kind=kind,
                        proof=LeadProof(
                            quote=quote_of(row.quote, policy.max_quote_chars),
                            url=row.url,
                            date=_date(row.posted_at),
                        ),
                    )
                )
        return found


class HnLeads:
    """Recent HN hiring posts for a role the need brings, or naming a competitor."""

    name = HN_POSTS

    async def find(self, db: AsyncSession, context: LeadContext) -> list[Lead]:
        policy = context.policy
        since = (datetime.now(UTC) - timedelta(days=HN_WINDOW_DAYS)).date()
        found: list[Lead] = []
        competitors = await context.competitors()
        for type_id, kind, text, exact in _terms(context, competitors, roles=True):
            rows = await leads_db.hn_posts(
                db, term=text, exact=exact, since=since, limit=policy.max_leads_per_search
            )
            for row in rows:
                if not _matches(text, row.excerpt, exact=exact):
                    continue
                proof = None
                if row.url:
                    proof = LeadProof(
                        quote=quote_of(row.excerpt, policy.max_quote_chars),
                        url=row.url,
                        date=row.event_date.isoformat() if row.event_date else None,
                    )
                found.append(Lead(HN_POSTS, type_id, None, row.domain, text, kind, proof))
        return found


class RegisterLeads:
    """YC and BetaList companies whose own description writes a need phrase."""

    name = "registers"

    async def find(self, db: AsyncSession, context: LeadContext) -> list[Lead]:
        policy = context.policy
        found: list[Lead] = []
        for company_type in context.types:
            for phrase in company_type.plan.need_phrases:
                rows = await leads_db.register_entries(
                    db, term=phrase, exact=False, limit=policy.max_leads_per_search
                )
                for row in rows:
                    source = YC if row.source == YC else BETALIST
                    url = (
                        f"https://www.ycombinator.com/companies/{row.external_id}"
                        if source == YC
                        else row.betalist_url
                    )
                    proof = (
                        LeadProof(quote_of(row.one_liner, policy.max_quote_chars), url)
                        if row.one_liner and url
                        else None
                    )
                    found.append(
                        Lead(source, company_type.id, row.name, row.domain, phrase, NEED, proof)
                    )
        return found
