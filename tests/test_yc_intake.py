from __future__ import annotations

import json
import logging

import httpx
import pytest

from app.core.settings import settings
from app.db import register_discoveries as register_db
from app.discovery import yc_directory as yc
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs import yc_intake as job
from app.net.fetcher import SafeFetcher
from app.services import yc_intake as svc
from tests.mock_transport import StreamingMockTransport, streaming_response

APP = "ABCDE12345"
KEY = "fakeSecuredKeyValue0123456789abcdefABCDEF=="
PAGE = (
    "<html><script>window.AlgoliaOpts = "
    + json.dumps({"app": APP, "key": KEY, "valid_until": 1})
    + ";</script></html>"
).encode()
HOST = f"{APP.lower()}-dsn.algolia.net"


def hit(slug, status="Active", website="https://acme.io/x", **extra):
    return {
        "slug": slug,
        "name": slug.title(),
        "website": website,
        "status": status,
        "batch": "Winter 2026",
        "isHiring": True,
        "industry": "Fintech",
        "industries": ["Fintech"],
        "regions": ["Remote", "United States of America"],
        "long_description": "x" * 5000,
        **extra,
    }


def facets(counts):
    return json.dumps({"hits": [], "nbHits": sum(counts.values()), "facets": {"batch": counts}})


def hits_body(hits, total=None):
    return json.dumps({"hits": hits, "nbHits": len(hits) if total is None else total})


class Yc:
    def __init__(self, counts, per_batch, page=PAGE, facet_status=200, batch_status=200):
        self.counts, self.per_batch, self.page = counts, per_batch, page
        self.facet_status, self.batch_status = facet_status, batch_status
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "www.ycombinator.com":
            return streaming_response(200, content=self.page, headers={"content-type": "text/html"})
        assert request.url.host == HOST
        js = {"content-type": "application/json"}
        flt = request.url.params.get("filters")
        if flt is None:
            return streaming_response(
                self.facet_status, content=facets(self.counts).encode(), headers=js
            )
        batch = flt.split('"')[1]
        return streaming_response(
            self.batch_status, content=self.per_batch[batch].encode(), headers=js
        )


async def _run(site: Yc, full_sync=True):
    stored: list[RegisterEntry] = []
    refreshed: list[RegisterEntry] = []

    async def store(entries):
        stored.extend(entries)
        return len(entries)

    async def refresh(entries):
        refreshed.extend(entries)
        return 0

    async def sleep(_):
        return None

    fetcher = SafeFetcher(job.YC_POLICY, transport=StreamingMockTransport(site.handler))
    try:
        outcome = await svc.run(
            fetcher=fetcher,
            policy=job.YC_POLICY,
            store=store,
            refresh=refresh,
            full_sync=full_sync,
            sleep=sleep,
        )
    finally:
        await fetcher.aclose()
    return outcome, stored, refreshed


BIG = {"Winter 2026": 90, "Summer 2025": 20, "Unspecified": 5}


def test_credentials_come_from_the_page_and_the_host_is_derived():
    creds = yc.parse_credentials(PAGE)
    assert (creds.app, creds.key, creds.host) == (APP, KEY, HOST)


@pytest.mark.parametrize(
    "body",
    [
        b"<html>nothing</html>",
        b"window.AlgoliaOpts = {not json};",
        b'window.AlgoliaOpts = {"app":"x.evil.com/","key":"' + KEY.encode() + b'"};',
        b'window.AlgoliaOpts = {"app":"ABCDE12345","key":"a b"};',
    ],
)
def test_bad_credentials_are_rejected(body):
    with pytest.raises(yc.YcParseError):
        yc.parse_credentials(body)


def test_batch_urls_are_filtered_and_reject_odd_names():
    creds = yc.parse_credentials(PAGE)
    assert "filters=batch%3A%22Winter+2026%22" in yc.batch_url(creds, "Winter 2026")
    with pytest.raises(ValueError):
        yc.batch_url(creds, 'x" OR status:"Active')


def test_newest_batches_sort_by_year_then_season():
    got = yc.newest_batches(["Winter 2025", "Fall 2025", "Summer 2026", "Unspecified"], 3)
    assert got == ["Summer 2026", "Fall 2025", "Winter 2025"]


def test_parse_hits_drops_rows_without_slug_and_reads_hiring_flag():
    body = hits_body([hit("a"), {"name": "x"}, {"slug": "b"}, "junk"]).encode()
    companies, total = yc.parse_hits(body)
    assert [c.slug for c in companies] == ["a"] and companies[0].is_hiring and total == 4


@pytest.mark.parametrize(
    ("regions", "country"),
    [
        (["Remote", "United States of America"], "US"),
        (["Fully Remote", "Canada"], "Canada"),
        (["Remote", "Unspecified"], "unknown"),
        ([], "unknown"),
    ],
)
def test_country(regions, country):
    assert svc.country_of(regions) == country


async def test_full_sync_reads_every_batch_and_keeps_only_active():
    site = Yc(
        BIG,
        {
            "Winter 2026": hits_body([hit("a"), hit("b", status="Inactive")]),
            "Summer 2025": hits_body([hit("c", website=None), hit("a")]),
            "Unspecified": hits_body([]),
        },
    )
    outcome, stored, refreshed = await _run(site)
    assert sorted(e.external_id for e in stored) == ["a", "c"]
    assert refreshed == stored
    by_id = {e.external_id: e for e in stored}
    assert by_id["a"].domain == "acme.io" and by_id["c"].domain is None
    assert by_id["a"].source == RegisterSource.YC and by_id["a"].industry_hint == "Fintech"
    assert len(by_id["a"].raw_data["long_description"]) == svc.MAX_LONG_DESCRIPTION
    assert (outcome.requests, outcome.failed, outcome.found) == (5, 0, 2)


async def test_incremental_reads_only_the_newest_batches():
    counts = {f"Winter {y}": 10 for y in range(2010, 2020)} | {"Summer 2026": 5}
    per_batch = {b: hits_body([hit(b.replace(" ", "-"))]) for b in counts}
    outcome, stored, _ = await _run(Yc(counts, per_batch), full_sync=False)
    assert outcome.requests == 2 + svc.INCREMENTAL_BATCHES
    assert "Summer-2026" in {e.external_id for e in stored}


async def test_a_missing_key_stores_nothing():
    outcome, stored, _ = await _run(Yc(BIG, {}, page=b"<html>redesign</html>"))
    assert (outcome.failed, outcome.requests, stored) == (1, 1, [])


async def test_auth_failure_stops_the_run(caplog):
    site = Yc(BIG, {}, facet_status=403)
    with caplog.at_level(logging.INFO):
        outcome, stored, _ = await _run(site)
    assert (outcome.failed, stored) == (1, [])
    assert "yc_intake.auth_failed" in caplog.text


async def test_a_suspiciously_small_index_is_not_trusted():
    site = Yc({"Winter 2026": 3}, {"Winter 2026": hits_body([hit("a")])})
    outcome, stored, _ = await _run(site)
    assert (outcome.failed, stored) == (1, [])
    assert len(site.requests) == 2


async def test_a_bad_batch_is_skipped_and_the_rest_kept():
    site = Yc(
        BIG,
        {
            "Winter 2026": "not json",
            "Summer 2025": hits_body([hit("c")]),
            "Unspecified": hits_body([]),
        },
    )
    outcome, stored, _ = await _run(site)
    assert [e.external_id for e in stored] == ["c"] and outcome.failed == 1


async def test_a_truncated_batch_is_counted_as_a_failure():
    site = Yc(
        BIG,
        {
            "Winter 2026": hits_body([hit("a")], total=1500),
            "Summer 2025": hits_body([]),
            "Unspecified": hits_body([]),
        },
    )
    outcome, stored, _ = await _run(site)
    assert outcome.failed == 1 and len(stored) == 1


async def test_rate_limits_back_off_then_give_up():
    site = Yc(BIG, {}, facet_status=429)
    delays: list[float] = []

    async def sleep(s):
        delays.append(s)

    fetcher = SafeFetcher(job.YC_POLICY, transport=StreamingMockTransport(site.handler))

    async def noop(_):
        return 0

    try:
        outcome = await svc.run(
            fetcher=fetcher,
            policy=job.YC_POLICY,
            store=noop,
            refresh=noop,
            full_sync=True,
            sleep=sleep,
        )
    finally:
        await fetcher.aclose()
    assert outcome.failed == 1
    assert [d for d in delays if d > 1] == list(svc.RATE_LIMIT_DELAYS)


async def test_the_key_is_never_logged(caplog):
    site = Yc(BIG, {"Winter 2026": "bad", "Summer 2025": "bad", "Unspecified": "bad"})
    with caplog.at_level(logging.DEBUG):
        await _run(site)
    assert KEY not in caplog.text


async def test_refresh_updates_changed_rows_only_and_never_inserts(db_session):
    entry = RegisterEntry(
        source=RegisterSource.YC,
        external_id="a",
        company_name="A",
        country="US",
        raw_data={"is_hiring": False},
    )
    assert await register_db.insert_batch(db_session, [entry]) == 1
    assert await register_db.count_source(db_session, RegisterSource.YC) == 1
    changed = RegisterEntry(
        source=RegisterSource.YC,
        external_id="a",
        company_name="A",
        country="US",
        raw_data={"is_hiring": True},
    )
    new = RegisterEntry(
        source=RegisterSource.YC, external_id="z", company_name="Z", country="US", raw_data={}
    )
    assert await register_db.refresh_raw_data(db_session, [changed, new]) == 1
    assert await register_db.refresh_raw_data(db_session, [changed]) == 0
    assert await register_db.count_source(db_session, RegisterSource.YC) == 1


async def test_the_job_does_nothing_when_the_flag_is_off(monkeypatch):
    called = []

    async def boom(**_):
        called.append(1)

    monkeypatch.setattr(svc, "run", boom)
    monkeypatch.setattr(settings, "yc_intake_enabled", False)
    await job.yc_intake_job({})
    assert called == []


def test_the_cron_is_weekly_on_wednesday():
    cron = job.cron_job()
    assert cron.weekday == {2} and cron.hour == {3} and cron.unique and not cron.run_at_startup
