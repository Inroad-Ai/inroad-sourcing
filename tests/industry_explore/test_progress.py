"""The live progress a waiting page reads while an industry is built."""

from __future__ import annotations

from app.pipelines.industry_explore.core import progress
from app.pipelines.industry_explore.core.policy import DEFAULT_POLICY
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.jobs.refresh_industries import progress_of
from tests.industry_explore.test_seed_rules import TEXTILES


class Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.data.pop(key, None)


class Sites:
    def usage(self):
        return {"homepages_read": 40, "homepages_unread": 2}


async def test_a_build_reports_its_stage_and_counts_then_clears():
    import datetime

    state = RefreshState(industry=TEXTILES, policy=DEFAULT_POLICY, run_date=datetime.date.today())
    state.stage, state.candidates_seen = "collect", 120
    state.usage["homepage_queue"] = 100
    redis = Redis()
    await progress.write(redis, TEXTILES.slug, progress_of(state, Sites()))
    read = await progress.read(redis, TEXTILES.slug)
    assert read is not None
    assert (read.step, read.candidates, read.sites_read, read.sites_total) == (
        "collect", 120, 42, 100,
    )  # fmt: skip
    await progress.clear(redis, TEXTILES.slug)
    assert await progress.read(redis, TEXTILES.slug) is None


async def test_a_broken_store_shows_no_progress():
    class Down:
        async def get(self, key):
            raise ConnectionError

    assert await progress.read(Down(), "x") is None
