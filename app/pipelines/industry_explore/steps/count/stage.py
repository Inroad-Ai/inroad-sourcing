"""Step 4a: counts that show where an industry is busy. Companies we know,
funding rounds in 12 months, hiring posts in 90 days, each by sub-industry.
A count whose source has never run is "not known yet" (None), never 0."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.db import activity as activity_db
from app.pipelines.industry_explore.db.sessions import Sessions
from app.pipelines.industry_explore.schemas.package import (
    Company,
    Counts,
    SoftwareRole,
    SubIndustryCounts,
)
from app.pipelines.industry_explore.steps.count.rules import (
    is_software_role,
    known_year,
    role_words,
    started_recent,
)

POSTS_PER_COMPANY = 20


class CountStage:
    name = "count"
    required = False

    def __init__(self, sessions: Sessions) -> None:
        self._sessions = sessions

    async def run(self, state: RefreshState) -> None:
        policy = state.policy
        domains = [company.domain for company in state.companies]
        now = datetime.now(UTC)
        since_funding = (now - timedelta(days=policy.funding_window_days)).date()
        since_hiring = now - timedelta(days=policy.hiring_window_days)
        async with self._sessions() as db:
            funding_known = await activity_db.has_funding_index(db)
            jobs_known = await activity_db.has_job_index(db)
            state.rounds = await activity_db.rounds(db, domains=domains, since=since_funding)
            hiring = await activity_db.post_counts(db, domains=domains, since=since_hiring)
            state.posts = await activity_db.recent_posts(
                db, domains=domains, since=since_hiring, per_domain=POSTS_PER_COMPANY
            )

        rounds_by = Counter(r.domain for r in state.rounds)
        posts_by: dict[str, list[activity_db.PostRow]] = defaultdict(list)
        for post in state.posts:
            posts_by[post.domain].append(post)
        for company in state.companies:
            mine = posts_by.get(company.domain, [])
            company.funding_rounds_12m = rounds_by.get(company.domain, 0)
            company.hiring_posts_90d = hiring.get(company.domain, 0)
            company.role_words = role_words(mine)
            software = [p for p in mine if is_software_role(p.title)]
            company.software_roles_90d = len(software)
            company.software_posts = [
                SoftwareRole(
                    title=p.title,
                    company_name=company.name,
                    domain=company.domain,
                    url=p.source_url,
                    seen_on=p.seen_from.date(),
                )
                for p in software
            ]

        def total(field: str, known: bool, members: list[Company]) -> int | None:
            return sum(getattr(c, field) for c in members) if known else None

        this_year = now.year
        by_sub = []
        for sub in state.industry.sub_industries:
            members = [c for c in state.companies if c.sub_industry == sub.slug]
            by_sub.append(
                SubIndustryCounts(
                    slug=sub.slug,
                    name=sub.name,
                    companies=len(members),
                    funding_rounds_12m=total("funding_rounds_12m", funding_known, members),
                    hiring_posts_90d=total("hiring_posts_90d", jobs_known, members),
                    known_year=known_year(members),
                    started_recent=started_recent(members, this_year=this_year),
                )
            )
        state.counts = Counts(
            companies=len(state.companies),
            funding_rounds_12m=total("funding_rounds_12m", funding_known, state.companies),
            hiring_posts_90d=total("hiring_posts_90d", jobs_known, state.companies),
            by_sub_industry=by_sub,
            known_year=known_year(state.companies),
            started_recent=started_recent(state.companies, this_year=this_year),
            sources_note=(
                "Counts cover the companies Introlee knows in this industry, not every "
                "company in the world: company lists, investor portfolio pages and "
                f"job boards, read on {now.date().isoformat()}."
            ),
            read_on=now.date(),
        )
