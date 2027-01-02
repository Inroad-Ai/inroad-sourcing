"""Register discovery sources: pure parsers, intake services over a mock
transport (no real network), the db layer and the cron wiring."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from sqlalchemy import select

from app.db import bluesky_state
from app.db import register_discoveries as register_db
from app.discovery import canada_corporations, ireland_cro, sec_edgar
from app.domain.register_discovery import RegisterEntry, RegisterSource, looks_like_tech
from app.jobs import worker
from app.jobs.register_common import API_POLICY
from app.models.register_discovery import RegisterDiscovery
from app.net.fetcher import SafeFetcher
from app.services import (
    canada_corporations_intake,
    ireland_cro_intake,
    sec_edgar_intake,
    singapore_acra_intake,
)
from tests.mock_transport import StreamingMockTransport, streaming_response

JSON = {"content-type": "application/json"}


def _json(payload) -> httpx.Response:
    return streaming_response(200, content=json.dumps(payload).encode(), headers=JSON)


async def _no_sleep(_: float) -> None:
    return None


class _Store:
    def __init__(self) -> None:
        self.batches: list[list[RegisterEntry]] = []

    async def __call__(self, entries: list[RegisterEntry]) -> int:
        self.batches.append(entries)
        return len(entries)


def _fetcher(handler, **kwargs) -> SafeFetcher:
    return SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler), **kwargs)


def _edgar_body(*names: str) -> dict:
    return {
        "hits": {
            "hits": [
                {
                    "_source": {
                        "file_num": [f"021-{i}"],
                        "display_names": [f"{n}  (CIK 000{i})"],
                        "file_date": "2026-11-20",
                        "form": "D",
                        "adsh": f"0001-{i}",
                        "biz_states": ["CA"],
                    }
                }
                for i, n in enumerate(names)
            ]
        }
    }


def test_edgar_url_and_parse():
    url = sec_edgar.build_search_url("software", date(2026, 11, 1), date(2026, 11, 8))
    assert url.startswith(sec_edgar.SEARCH_URL) and "forms=D" in url and "startdt=2026-11-01" in url
    filings = sec_edgar.parse_search_results(json.dumps(_edgar_body("Acme Software LLC")).encode())
    assert filings[0].company_name == "Acme Software LLC"
    assert filings[0].file_number == "021-0" and filings[0].state == "CA"


def test_edgar_rejects_unexpected_body():
    with pytest.raises(sec_edgar.EdgarParseError):
        sec_edgar.parse_search_results(b"<html>")


@pytest.mark.asyncio
async def test_edgar_intake_sends_user_agent_dedupes_and_caps_requests():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json(_edgar_body("Acme Software LLC"))  # same filing for every query

    store = _Store()
    fetcher = _fetcher(handler, extra_headers={"User-Agent": "IntroLee/1.0 (test@example.com)"})
    outcome = await sec_edgar_intake.run(
        fetcher=fetcher, policy=API_POLICY, store=store, today=date(2026, 11, 28), sleep=_no_sleep
    )
    await fetcher.aclose()
    assert len(seen) == len(sec_edgar.TECH_QUERIES) <= sec_edgar_intake.MAX_REQUESTS
    assert all(r.headers["user-agent"] == "IntroLee/1.0 (test@example.com)" for r in seen)
    assert outcome.found == 1 and len(store.batches[0]) == 1
    assert store.batches[0][0].source == RegisterSource.SEC_EDGAR


@pytest.mark.asyncio
async def test_edgar_intake_survives_a_failed_query():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(200, content=b"not json", headers=JSON)

    store = _Store()
    fetcher = _fetcher(handler)
    outcome = await sec_edgar_intake.run(
        fetcher=fetcher, policy=API_POLICY, store=store, sleep=_no_sleep
    )
    await fetcher.aclose()
    assert outcome.failed == len(sec_edgar.TECH_QUERIES)
    assert store.batches == []


def _cro_body(rows) -> dict:
    return {
        "result": {
            "records": [
                {
                    "company_num": n,
                    "company_name": name,
                    "company_status": status,
                    "company_type": "LTD",
                    "company_address_1": "1 Main St",
                    "company_address_2": "Cork",
                }
                for n, name, status in rows
            ]
        }
    }


@pytest.mark.asyncio
async def test_cro_intake_keeps_only_active_companies():
    body = _cro_body([(1, "Live Software Ltd", "Normal "), (2, "Gone Software Ltd", "Dissolved")])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == ireland_cro.CRO_HOST
        return _json(body)

    store = _Store()
    fetcher = _fetcher(handler)
    await ireland_cro_intake.run(fetcher=fetcher, policy=API_POLICY, store=store, sleep=_no_sleep)
    await fetcher.aclose()
    assert [e.external_id for e in store.batches[0]] == ["1"]
    assert store.batches[0][0].country == "IE"


def _acra_body(rows) -> dict:
    return {
        "result": {
            "records": [
                {
                    "uen": u,
                    "entity_name": n,
                    "uen_status_desc": s,
                    "entity_type_desc": "Local Company",
                }
                for u, n, s in rows
            ]
        }
    }


@pytest.mark.asyncio
async def test_acra_intake_keeps_only_registered_entities():
    body = _acra_body(
        [("201301252E", "Vision Software", "Registered"), ("1984N", "Old", "Deregistered")]
    )
    store = _Store()
    fetcher = _fetcher(lambda r: _json(body))
    await singapore_acra_intake.run(
        fetcher=fetcher, policy=API_POLICY, store=store, sleep=_no_sleep
    )
    await fetcher.aclose()
    assert [e.external_id for e in store.batches[0]] == ["201301252E"]


@pytest.mark.asyncio
async def test_paging_stops_on_a_short_page_and_continues_on_a_full_one():
    pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        pages.append(request.url.params["q"] + str(offset))
        rows = [(f"{offset + i}", f"Co {offset + i}", "Registered") for i in range(100)]
        return _json(_acra_body(rows if offset < 100 else rows[:3]))

    fetcher = _fetcher(handler)
    await singapore_acra_intake.run(
        fetcher=fetcher, policy=API_POLICY, store=_Store(), sleep=_no_sleep
    )
    await fetcher.aclose()
    assert pages[:3] == ["software0", "software100", "technology0"]


_CANADA_CSV = (
    "Corporation number,Business number (BN),Corporate name - form 1,Corporate name - form 2,"
    "Governing legislation,Status,Status Detail,Anniversary date,Year of last annual filing,"
    "Date of last annual meeting,Street,Street 2,City/town,Province/territory,Country,"
    "Postal code,Minimum number of directors,Maximum number of directors\n"
    "1,2,Maple Software Inc.,,CBCA,Active,,2013-10-10,2026,2023-10-10,x,,Ottawa,ON,CA,K2K,1,12\n"
    "2,3,8448566 CANADA INC.,,CBCA,Active,,2013-03-01,2026,2026-03-03,y,,Laval,QC,CA,H9S,1,15\n"
)


@pytest.mark.asyncio
async def test_canada_intake_filters_by_name_while_parsing():
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(
            200, content=_CANADA_CSV.encode(), headers={"content-type": "text/csv"}
        )

    store = _Store()
    fetcher = _fetcher(handler)
    outcome = await canada_corporations_intake.run(fetcher=fetcher, policy=API_POLICY, store=store)
    await fetcher.aclose()
    assert outcome.found == 1
    assert store.batches[0][0].company_name == "Maple Software Inc."
    assert store.batches[0][0].region == "ON"


def test_canada_rejects_unexpected_header():
    with pytest.raises(canada_corporations.CanadaParseError):
        canada_corporations.parse_corporations(b"a,b\n1,2\n")


def test_looks_like_tech():
    assert looks_like_tech("Maple Software Inc.")
    assert looks_like_tech("Acme AI Ltd")
    assert looks_like_tech("Nordic Technologies")
    assert not looks_like_tech("8448566 CANADA INC.")
    assert not looks_like_tech("Aircraft Dataless Bakery")


def test_every_cron_is_registered():
    names = {c.name for c in worker.WorkerSettings.cron_jobs}
    assert {
        "cron:sec_edgar_intake_job",
        "cron:ireland_cro_intake_job",
        "cron:singapore_acra_intake_job",
        "cron:canada_corporations_intake_job",
        "cron:bluesky_intake_job",
    } <= names


def _entry(ext: str, source: str = RegisterSource.SEC_EDGAR) -> RegisterEntry:
    return RegisterEntry(source=source, external_id=ext, company_name=f"Co {ext}", country="US")


@pytest.mark.asyncio
async def test_insert_batch_skips_repeats(db_session):
    assert await register_db.insert_batch(db_session, [_entry("a"), _entry("b")]) == 2
    assert await register_db.insert_batch(db_session, [_entry("a"), _entry("c")]) == 1
    assert await register_db.insert_batch(db_session, []) == 0


@pytest.mark.asyncio
async def test_claim_and_mark_processed(db_session):
    await register_db.insert_batch(
        db_session, [_entry("a"), _entry("b"), _entry("x", RegisterSource.IRELAND_CRO)]
    )
    claimed = await register_db.claim_unprocessed(db_session, RegisterSource.SEC_EDGAR, 10)
    assert {r.external_id for r in claimed} == {"a", "b"}
    await register_db.mark_processed(db_session, claimed[0].id, "acme.com")
    again = await register_db.claim_unprocessed(db_session, RegisterSource.SEC_EDGAR, 10)
    assert len(again) == 1
    done = await db_session.scalar(
        select(RegisterDiscovery).where(RegisterDiscovery.id == claimed[0].id)
    )
    await db_session.refresh(done)
    assert done.processed and done.domain == "acme.com" and done.processed_at is not None


@pytest.mark.asyncio
async def test_bluesky_cursor_only_moves_forward(db_session):
    assert await bluesky_state.get_cursor(db_session) is None
    await bluesky_state.save_cursor(db_session, 100)
    await bluesky_state.save_cursor(db_session, 50)
    await bluesky_state.save_cursor(db_session, 200)
    await db_session.flush()
    assert await bluesky_state.get_cursor(db_session) == 200
