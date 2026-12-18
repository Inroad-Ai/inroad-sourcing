"""Step 7: one package for the industry, its totals, and the decision to
publish or hold. Writing it is the job's: under the claim check, with the
next version given in the same statement."""

from __future__ import annotations

from app.pipelines.industry_explore.core import hand_picked
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.schemas.package import (
    Community,
    Counts,
    Course,
    IndustryPackage,
    Primer,
    SubIndustry,
    Totals,
)
from app.pipelines.industry_explore.steps.publish.rules import decide


class PublishStage:
    name = "publish"
    required = True

    def __init__(self, previous_totals: dict[str, int] | None) -> None:
        self._previous_totals = previous_totals

    async def run(self, state: RefreshState) -> None:
        industry = state.industry
        counts = state.counts or Counts(
            companies=len(state.companies),
            funding_rounds_12m=None,
            hiring_posts_90d=None,
            by_sub_industry=[],
            sources_note="Counts are not known yet.",
            read_on=state.run_date,
        )
        state.package = IndustryPackage(
            slug=industry.slug,
            name=industry.name,
            blurb=industry.blurb,
            summary=state.summary,
            sub_industries=[SubIndustry(slug=s.slug, name=s.name) for s in industry.sub_industries],
            counts=counts,
            companies=state.companies,
            problems=state.problems,
            problems_shown_first=state.policy.problems_shown_first,
            events=state.events,
            people=state.people,
            communities=[
                Community(name=c.name, url=c.url, why_join=c.why_join)
                for c in hand_picked.communities(industry.slug)
            ],
            primer=(state.primer or Primer(status="not_ready")).model_copy(
                update={
                    "courses": [
                        Course(title=c.title, url=c.url) for c in hand_picked.courses(industry.slug)
                    ]
                }
            ),
            missing=sorted(set(state.missing)),
            notes=state.notes,
        )
        totals = Totals(
            companies=len(state.companies),
            funding_rounds_12m=counts.funding_rounds_12m or 0,
            problems=sum(1 for p in state.problems if p.kind != "unknown"),
        )
        state.totals = totals.model_dump()
        state.publish, state.hold_reason = decide(
            state.totals,
            self._previous_totals,
            hold_below_share=state.policy.hold_below_share,
        )
