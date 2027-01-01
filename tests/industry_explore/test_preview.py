"""The first results a waiting page shows while an industry is built."""

from __future__ import annotations

import contextlib
import datetime

from app.pipelines.industry_explore.core import preview
from app.pipelines.industry_explore.core.policy import DEFAULT_POLICY
from app.pipelines.industry_explore.core.state import RefreshState
from app.pipelines.industry_explore.jobs import refresh_industries as job
from app.pipelines.industry_explore.schemas.package import Company, PreviewCompany, Problem
from app.pipelines.industry_explore.steps.collect.homepage import HomepageReader, SiteRead
from app.pipelines.industry_explore.steps.sort.rules import SortInput
from app.pipelines.industry_explore.steps.sort.stage import _show
from tests.industry_explore.test_progress import Redis
from tests.industry_explore.test_seed_rules import TEXTILES


def new_state() -> RefreshState:
    return RefreshState(industry=TEXTILES, policy=DEFAULT_POLICY, run_date=datetime.date.today())


def item(number: int, name: str) -> SortInput:
    return SortInput(number, f"{name.lower()}.example.com", name, "Weaves.", None, "h")


def label(domain: str, verdict: str, slug: str | None) -> dict:
    return {
        "domain": domain,
        "verdict": verdict,
        "industry_slug": slug,
        "one_line": "Weaves cotton.",
        "sub_industry": "weaving",
    }


def test_a_company_is_checked_then_found_or_dropped():
    state = new_state()
    state.being_checked = {"loom.example.com": "Loom", "bank.example.com": "Bank"}
    assert [(c.name, c.checked) for c in preview.preview_of(state).companies] == [
        ("Bank", False),
        ("Loom", False),
    ]
    _show(
        state,
        [item(1, "Loom"), item(2, "Bank")],
        [
            label("loom.example.com", "accepted", TEXTILES.slug),
            label("bank.example.com", "accepted", "fintech"),
        ],
    )
    shown = preview.preview_of(state).companies
    assert [(c.name, c.checked, c.one_line) for c in shown] == [("Loom", True, "Weaves cotton.")]
    assert job.progress_of(state, None).companies == 1


def test_a_site_read_late_is_still_sent():
    """The page is never stuck on the first few while the rest are read."""
    state = new_state()
    for n in range(40):
        state.being_checked[f"{n}.example.com"] = str(n)
    sent = preview.preview_of(state).companies
    assert [c.name for c in sent] == [str(n) for n in range(39, 39 - preview.MAX_COMPANIES, -1)]
    # Once some belong they lead, in the order they were found.
    state.sorted_early = [
        PreviewCompany(domain=f"{n}.example.org", name=n, checked=True) for n in ("zed", "abe")
    ]
    sent = preview.preview_of(state).companies
    assert [c.name for c in sent[:3]] == ["zed", "abe", "39"]


def test_the_final_list_keeps_the_order_already_on_screen():
    state = new_state()
    state.sorted_early = [
        PreviewCompany(domain=f"{n}.example.com", name=n, checked=True) for n in ("zed", "abe")
    ]
    state.companies = [
        Company(domain=f"{n}.example.com", name=n, quote="q") for n in ("abe", "new", "zed")
    ]
    assert [c.name for c in preview.preview_of(state).companies] == ["zed", "abe", "new"]


def test_only_a_few_are_sent_and_unnamed_problems_are_left_out():
    state = new_state()
    state.companies = [
        Company(domain=f"{n}.example.com", name=str(n), quote="q") for n in range(40)
    ]
    state.problems = [
        Problem(slug=k, title=k, summary="s", kind=k, approaches=[], domains=["0.example.com"])
        for k in ("shared", "unknown")
    ]
    found = preview.preview_of(state)
    assert len(found.companies) == preview.MAX_COMPANIES
    assert [(p.slug, p.company_count) for p in found.problems] == [("shared", 1)]


async def test_it_is_kept_while_the_build_runs_and_cleared_after():
    redis = Redis()
    state = new_state()
    state.being_checked = {"loom.example.com": "Loom"}
    await preview.write(redis, TEXTILES.slug, preview.preview_of(state))
    read = await preview.read(redis, TEXTILES.slug)
    assert read is not None and read.companies[0].name == "Loom"
    await preview.clear(redis, TEXTILES.slug)
    assert await preview.read(redis, TEXTILES.slug) is None


async def test_a_broken_store_never_stops_a_build():
    class Down:
        async def _fail(self, *args, **kwargs):
            raise ConnectionError

        set = get = delete = _fail

    await preview.write(Down(), "x", preview.preview_of(new_state()))
    assert await preview.read(Down(), "x") is None
    await preview.clear(Down(), "x")


async def test_a_daily_refresh_sends_no_preview(monkeypatch):
    """Its last version is on the page, so only a first build sends one."""

    class Stop(Exception):
        pass

    async def stop(seconds):
        raise Stop

    monkeypatch.setattr(job.asyncio, "sleep", stop)
    for previous, sent in ((None, True), (object(), False)):
        redis, state = Redis(), new_state()
        state.previous = previous  # type: ignore[assignment]
        with contextlib.suppress(Stop):
            await job._report(redis, state, None)
        assert (preview.key(TEXTILES.slug) in redis.data) is sent


async def test_each_site_is_told_as_soon_as_it_is_read():
    reader = HomepageReader(None, max_chars=100)  # type: ignore[arg-type]

    async def read_one(domain: str) -> SiteRead:
        return SiteRead(domain, ok=domain != "closed.example.com")

    reader.read_one = read_one  # type: ignore[method-assign]
    told: list[str] = []
    counts: list[int] = []

    def on_read(read: SiteRead) -> None:
        told.append(read.domain)
        counts.append(reader.read + reader.unread)

    reads = await reader.read_all(
        ["loom.example.com", "closed.example.com"], concurrency=1, seconds=5, on_read=on_read
    )
    assert told == [r.domain for r in reads] and counts == [1, 2]
    assert reader.usage() == {"homepages_read": 1, "homepages_unread": 1}
