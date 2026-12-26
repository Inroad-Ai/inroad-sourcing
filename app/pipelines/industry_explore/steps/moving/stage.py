"""Step 4b: one feed of real events in the industry. Funding rounds and
hiring posts for every company (already in our tables); company news for
today's watch list (the busiest, then the others in turns). Each event has
the date it happened and how strong its proof is. Nothing is deleted here:
inroad-api adds new events to its feed and keeps the old ones."""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from app.core.errors import AppError
from app.core.logging import exception_fields
from app.core.service_auth import ServiceCaller, ServiceScope
from app.db import funding_rounds as funding_db
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.db import news_hits as news_db
from app.pipelines.industry_explore.db.sessions import Sessions
from app.pipelines.industry_explore.schemas.package import Event
from app.pipelines.industry_explore.shared.text import clip, stable_key
from app.pipelines.industry_explore.steps.count.rules import is_software_role
from app.pipelines.industry_explore.steps.moving.rules import SIGNAL_KINDS, money, watch_list
from app.pipelines.industry_explore.steps.seed.news import company_of, subject
from app.schemas.company_signals import SignalDates
from app.services import signal_api

logger = logging.getLogger(__name__)

HIRING_EVENT_DAYS = 30
SIGNALS_PER_COMPANY = 20
# Press found for the industry by search, and third-party headlines, older
# than this are not news any more.
NEWS_DAYS = 45
PORTFOLIO_PROVIDER = "portfolio"
# Signal runs are owned by a caller; the industry refresh asks as itself.
NEWS_OFF = {"signal_collection_disabled", "no_signal_providers_enabled"}
NEWS_CALLER = ServiceCaller(service="industry-explore", scope=ServiceScope.SIGNALS_COLLECT)


class MovingStage:
    name = "moving"
    required = False

    def __init__(self, sessions: Sessions) -> None:
        self._sessions = sessions

    async def run(self, state: RefreshState) -> None:
        policy = state.policy
        today = state.run_date
        names = {c.domain: c.name for c in state.companies}
        state.watched = watch_list(
            state.companies,
            run_date=today,
            active=policy.active_companies_per_day,
            rotation=policy.rotation_companies_per_day,
        )
        await self._collect_news(state)
        events: list[Event] = []
        events += await self._funding(state, names)
        events += self._hiring(state, names)
        events += await self._news(
            state, names, funded={e.domain for e in events if e.kind == "funding"}
        )
        events += await self._searched(state, names)
        per_company: dict[str, int] = defaultdict(int)
        kept: list[Event] = []
        seen: set[str] = set()
        for event in sorted(events, key=lambda e: (e.happened_on, e.key), reverse=True):
            who = event.domain or event.company_name
            if event.key in seen or per_company[who] >= policy.max_events_per_company:
                continue
            seen.add(event.key)
            per_company[who] += 1
            kept.append(event)
        state.events = kept

    async def _collect_news(self, state: RefreshState) -> None:
        """Starts one news read per watched company per day. They finish in the
        background, so today's feed shows what earlier reads found. A company
        read recently is skipped by the signal run itself."""
        async with self._sessions() as db:
            for domain in state.watched:
                try:
                    await signal_api.start_signal_run(
                        db,
                        caller=NEWS_CALLER,
                        domain=domain,
                        request_id=f"industry-news:{state.run_date.isoformat()}:{domain}",
                    )
                except AppError as exc:
                    if exc.code in NEWS_OFF:
                        return
                    continue
                except Exception as exc:  # noqa: BLE001 - one company never stops the feed
                    logger.warning(
                        "industry_refresh.news_request_failed",
                        extra={
                            "extra_fields": {
                                "industry": state.industry.slug,
                                **exception_fields(exc),
                            }
                        },
                    )

    async def _funding(self, state: RefreshState, names: dict[str, str]) -> list[Event]:
        if not state.rounds:
            return []
        async with self._sessions() as db:
            sources = await funding_db.sources_for(db, round_ids=[r.id for r in state.rounds])
        by_round = defaultdict(list)
        for source in sources:
            by_round[source.round_id].append(source)
        events = []
        for r in state.rounds:
            proofs = by_round.get(r.id, [])
            press = [s for s in proofs if s.provider != PORTFOLIO_PROVIDER]
            first = (press or proofs)[0] if press or proofs else None
            stage = f"a {r.stage} round" if r.stage else "a funding round"
            name = names.get(r.domain, r.company_name or r.domain)
            events.append(
                Event(
                    key=stable_key("funding", r.id),
                    kind="funding",
                    title=f"{name} raised {stage}{money(r.amount_usd)}",
                    domain=r.domain,
                    company_name=name,
                    happened_on=r.announced_on,
                    proof="press" if press else "listing",
                    source_url=first.url if first else None,
                    source_name=first.provider if first else "funding index",
                    found_on=state.run_date,
                )
            )
        return events

    def _hiring(self, state: RefreshState, names: dict[str, str]) -> list[Event]:
        """One event per company per day it posted, newest posts only."""
        since = datetime.now(UTC) - timedelta(days=HIRING_EVENT_DAYS)
        days: dict[tuple[str, object], list] = defaultdict(list)  # type: ignore[type-arg]
        for post in state.posts:
            if post.seen_from >= since:
                days[(post.domain, post.seen_from.date())].append(post)
        events = []
        for (domain, day), posts in days.items():
            software = sum(1 for p in posts if is_software_role(p.title))
            what = (
                f"{len(posts)} new roles"
                if len(posts) > 1
                else f"a new role: {clip(posts[0].title, 80)}"
            )
            if software and len(posts) > 1:
                what += f", {software} in software"
            events.append(
                Event(
                    key=stable_key("hiring", domain, day),
                    kind="hiring",
                    title=f"{names.get(domain, domain)} posted {what}",
                    domain=domain,
                    company_name=names.get(domain, domain),
                    happened_on=day,  # type: ignore[arg-type]
                    proof="job_board",
                    source_url=posts[0].source_url,
                    source_name="job board",
                    found_on=state.run_date,
                )
            )
        return events

    async def _news(
        self, state: RefreshState, names: dict[str, str], *, funded: set[str]
    ) -> list[Event]:
        """Company news already collected for the watch list. A funding
        report is left out when the funding index has the round."""
        events: list[Event] = []
        oldest = state.run_date - timedelta(days=NEWS_DAYS)
        async with self._sessions() as db:
            for domain in state.watched:
                try:
                    page = await signal_api.list_company_signals(
                        db,
                        domain=domain,
                        limit=SIGNALS_PER_COMPANY,
                        cursor=None,
                        include_invalidated=False,
                        current_only=False,
                    )
                except AppError:
                    state.removed["news_unreadable"] += 1
                    continue
                except Exception as exc:  # noqa: BLE001 - one company never stops the feed
                    logger.warning(
                        "industry_refresh.news_failed",
                        extra={
                            "extra_fields": {
                                "industry": state.industry.slug,
                                **exception_fields(exc),
                            }
                        },
                    )
                    continue
                for signal in page.signals:
                    kind = SIGNAL_KINDS.get(signal.signal_type, "other")
                    when = _day_of(signal.dates)
                    if when is None or when < oldest or (kind == "funding" and domain in funded):
                        continue
                    own = signal.provenance.claim_source == "company_statement"
                    events.append(
                        Event(
                            key=stable_key("signal", signal.id),
                            kind=kind,  # type: ignore[arg-type]
                            title=clip(signal.title, 200),
                            domain=domain,
                            company_name=names.get(domain, domain),
                            happened_on=when,
                            proof="own_page" if own else "press",
                            source_url=signal.source.url,
                            source_name=signal.source.publisher_host,
                            found_on=state.run_date,
                        )
                    )
        return events

    async def _searched(self, state: RefreshState, names: dict[str, str]) -> list[Event]:
        """Dated news found by searching for the industry: about one of its
        companies when it names one, else about the company its headline names."""
        async with self._sessions() as db:
            hits = await news_db.since(
                db, slug=state.industry.slug, day=state.run_date - timedelta(days=NEWS_DAYS)
            )
        events: list[Event] = []
        for hit in hits:
            if not hit.dated:
                continue  # an undated result may be years old
            domain = company_of(hit.title, hit.description, hit.host, names)
            named = subject(hit.title) if domain is None else None
            if domain is None and named is None:
                continue
            events.append(
                Event(
                    key=stable_key("search", hit.url),
                    kind=hit.kind,  # type: ignore[arg-type]
                    title=clip(hit.title, 200),
                    domain=domain or "",
                    company_name=names.get(domain, domain) if domain else named or "",
                    happened_on=hit.happened_on,
                    proof="own_page" if hit.host == domain else "press",
                    source_url=hit.url,
                    source_name=hit.host,
                    found_on=state.run_date,
                )
            )
        return events


def _day_of(dates: SignalDates) -> date | None:
    """The event's own date, else when it was published, else when the news
    index saw it."""
    if dates.event_date is not None:
        return dates.event_date.start
    if dates.published_at is not None:
        return dates.published_at.value.date()
    if dates.provider_seen_at is not None:
        return dates.provider_seen_at.date()
    return None
