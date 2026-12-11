"""Israel (data.gov.il) open-data intake. No real network: every body is a
small inline sample shaped like the live response (checked Dec 2026)."""

from __future__ import annotations

import json
from datetime import date
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.discovery.open_sources import israel_companies as fi
from app.domain.open_sources import OpenSourceParseError
from app.domain.register_discovery import RegisterEntry
from app.jobs.register_common import API_POLICY
from app.net.fetcher import SafeFetcher
from app.services import open_source_intake
from tests.mock_transport import StreamingMockTransport, streaming_response

TODAY = date(2026, 12, 10)


def _json(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode()


def _params(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def _no_sleep(_: float) -> None:
    return None


class _Store:
    def __init__(self) -> None:
        self.entries: list[RegisterEntry] = []

    async def __call__(self, entries: list[RegisterEntry]) -> int:
        self.entries.extend(entries)
        return len(entries)


# ------------------------------------------------------------------ France


# ------------------------------------------------------------------ Israel


def _il_record(**overrides) -> dict:
    record = {
        "_id": 1,
        "מספר חברה": 517445516,
        "שם חברה": "אלבו בינה מלאכותית בע~מ",
        "שם באנגלית": "ELBOW AI LTD",
        "סוג תאגיד": "ישראלית חברה פרטית",
        "סטטוס חברה": "פעילה",
        "תאור חברה": "",
        "מטרת החברה": "לעסוק בכל עיסוק חוקי",
        "תאריך התאגדות": "07/12/2026",
        "שם עיר": "רמת גן",
    }
    record.update(overrides)
    return record


def _il_body(*records: dict) -> bytes:
    return _json({"success": True, "result": {"records": list(records), "total": len(records)}})


def test_israel_filters_on_each_recent_day_and_active_status():
    pages = fi.israel_pages(TODAY)
    assert len(pages) == fi.ISRAEL_MAX_PAGES
    params = _params(pages[1].url)
    assert params["resource_id"] == fi.ISRAEL_RESOURCE_ID
    assert (params["limit"], params["offset"]) == ("500", "500")
    assert params["sort"] == "מספר חברה asc"
    filters = json.loads(params["filters"])
    assert filters["סטטוס חברה"] == "פעילה"
    days = filters["תאריך התאגדות"]
    assert len(days) == fi.ISRAEL_LOOKBACK_DAYS + 1
    assert (days[0], days[-1]) == ("10/12/2026", "26/11/2026")


def test_israel_keeps_new_israeli_tech_companies_with_their_english_name():
    parsed = fi.israel_parse(_il_body(_il_record()), TODAY)
    (entry,) = parsed.entries
    assert (entry.source, entry.external_id, entry.company_name, entry.country, entry.region) == (
        "israel_companies",
        "517445516",
        "ELBOW AI LTD",
        "IL",
        "רמת גן",
    )
    assert entry.raw_data["incorporated_on"] == "2026-12-07"
    assert entry.raw_data["hebrew_name"] == 'אלבו בינה מלאכותית בע"מ'


def test_israel_matches_hebrew_tech_words_and_falls_back_to_the_hebrew_name():
    record = _il_record(**{"שם באנגלית": "", "שם חברה": "אלון טכנולוגיה בע~מ"})
    described = _il_record(
        **{
            "מספר חברה": 517442596,
            "שם באנגלית": "RENTOV MARKET LTD",
            "תאור חברה": "פלטפורמה דיגיטלית להעברת שכירות",
        }
    )
    parsed = fi.israel_parse(_il_body(record, described), TODAY)
    assert [e.company_name for e in parsed.entries] == ['אלון טכנולוגיה בע"מ', "RENTOV MARKET LTD"]
    assert parsed.entries[1].industry_hint == "פלטפורמה דיגיטלית להעברת שכירות"


@pytest.mark.parametrize(
    "overrides",
    [
        {"שם באנגלית": "JEWISH BISTRO DAVIS LTD", "שם חברה": "ג'ואיש ביסטרו בע~מ"},  # not tech
        {"סטטוס חברה": "מחוקה"},  # struck off
        {"סוג תאגיד": "חוץ חברה פרטית"},  # foreign company's branch
        {"תאריך התאגדות": "01/01/2026"},  # too old
        {"תאריך התאגדות": "2026-12-07"},  # not the register's date format
        {"מספר חברה": None},
    ],
)
def test_israel_drops_records_outside_scope(overrides):
    parsed = fi.israel_parse(_il_body(_il_record(**overrides)), TODAY)
    assert (parsed.raw_rows, parsed.entries) == (1, [])


def test_israel_rejects_an_unexpected_body():
    with pytest.raises(OpenSourceParseError):
        fi.israel_parse(b"<html>blocked</html>", TODAY)
    with pytest.raises(OpenSourceParseError):
        fi.israel_parse(_json({"success": False, "error": {"message": "x"}}), TODAY)


# ------------------------------------------------------------------ end to end


@pytest.mark.asyncio
async def test_israel_spec_runs_through_the_service_until_a_short_page():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        offset = int(request.url.params["offset"])
        records = [_il_record(**{"מספר חברה": 517000000 + offset + i}) for i in range(500)]
        return streaming_response(200, content=_il_body(*records[: 500 if offset == 0 else 3]))

    store = _Store()
    fetcher = SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler))
    outcome = await open_source_intake.run(
        fi.ISRAEL_COMPANIES,
        fetcher=fetcher,
        policy=API_POLICY,
        store=store,
        today=TODAY,
        sleep=_no_sleep,
    )
    await fetcher.aclose()
    assert seen == ["data.gov.il", "data.gov.il"]
    assert (outcome.requests, outcome.failed, outcome.found) == (2, 0, 503)
