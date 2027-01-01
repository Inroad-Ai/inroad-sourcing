"""Step 2: one clean company list for the industry, from the sources sourcing
already reads. Hint words choose the candidates (the sort step decides),
repeats are joined by website, and a company with no line about itself gets
its home page read once. No paid search, no model."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from app.pipelines.industry_explore.core.industry_list import hint_pattern
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.db import companies as companies_db
from app.pipelines.industry_explore.db.sessions import Sessions
from app.pipelines.industry_explore.models.industry_company import IndustryCompanyRaw
from app.pipelines.industry_explore.shared.text import content_hash
from app.pipelines.industry_explore.steps.collect.homepage import SiteRead
from app.pipelines.industry_explore.steps.collect.rules import merge


class SiteReader(Protocol):
    async def read_all(
        self,
        domains: list[str],
        *,
        concurrency: int,
        seconds: float,
        on_read: Callable[[SiteRead], None] | None = None,
    ) -> list[SiteRead]: ...


class CollectStage:
    name = "collect"
    required = True

    def __init__(self, sessions: Sessions, sites: SiteReader | None) -> None:
        self._sessions = sessions
        self._sites = sites

    async def run(self, state: RefreshState) -> None:
        policy = state.policy
        async with self._sessions() as db:
            # One asked for in a place reads only what its own search found
            # there; the shared sources carry no reliable country.
            rows = await companies_db.leads(
                db,
                pattern=hint_pattern(state.industry),
                limit=policy.max_candidates,
                seeded_for=state.industry.slug if state.industry.location else None,
            )
            if len(rows) >= policy.max_candidates:
                state.notes.append(
                    f"The hint words matched {policy.max_candidates} rows or more; "
                    "the newest were read."
                )
            portfolios = await companies_db.portfolio_listings(
                db, domains=sorted({row.domain for row in rows})
            )
            drafts = merge(state.industry, rows, portfolios)
            known = await companies_db.stored(db, domains=list(drafts))
            to_save = []
            for domain, draft in drafts.items():
                row = draft.row(max_description=policy.max_description_chars)
                old = known.get(domain)
                # A line read from the site stays until a source gives one.
                if row["description"] is None and old is not None and old.description:
                    row |= {
                        "description": old.description,
                        "description_source": old.description_source,
                        "description_url": old.description_url,
                        "content_hash": content_hash(draft.name, old.description),
                    }
                to_save.append(row)
            await companies_db.save_companies(db, rows=to_save)
        state.candidates_seen = len(drafts)
        state.candidates = sorted(drafts)
        state.removed["hint_only_provenance"] += len({r.domain for r in rows}) - len(drafts)
        if self._sites is not None:
            await self._read_sites(self._sites, state, known, to_save)

    async def _read_sites(
        self,
        sites: SiteReader,
        state: RefreshState,
        known: dict[str, IndustryCompanyRaw],
        saved: list[dict[str, Any]],
    ) -> None:
        """Undescribed companies first, then any site not checked for
        `recheck_days`, so a closed site is noticed and hidden."""
        policy = state.policy
        now = datetime.now(UTC)
        stale_before = now - timedelta(days=policy.recheck_days)

        def due(domain: str) -> bool:
            old = known.get(domain)
            return old is None or old.last_checked_at is None or old.last_checked_at < stale_before

        undescribed = [r["domain"] for r in saved if not r["description"] and due(r["domain"])]
        recheck = [r["domain"] for r in saved if r["description"] and due(r["domain"])]
        queue = (undescribed + recheck)[: policy.homepage_reads_per_run]
        if not queue:
            return
        names = {r["domain"]: r["name"] for r in saved}
        described = {r["domain"] for r in saved if r["description"]}
        # Known before the reads: the waiting page shows "13 of 26 websites".
        state.usage["homepage_queue"] = len(queue)

        def show(read: SiteRead) -> None:
            if read.ok and (read.text or read.domain in described):
                state.being_checked[read.domain] = names[read.domain]

        reads = await sites.read_all(
            queue,
            concurrency=policy.homepage_concurrency,
            seconds=policy.homepage_seconds,
            on_read=show,
        )
        async with self._sessions() as db:
            for read in reads:
                # A source's own line wins; the read only checks the site.
                text = None if read.domain in described else read.text
                await companies_db.save_site_read(
                    db,
                    domain=read.domain,
                    status="ok" if read.ok else "unreadable",
                    description=text,
                    url=read.url if text else None,
                    content_hash=content_hash(names[read.domain], text) if text else None,
                    checked_at=now,
                )
