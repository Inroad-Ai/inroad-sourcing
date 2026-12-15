"""Grant sources (app/discovery/open_sources/grants.py): NIH RePORTER, the
SBIR.gov award file and UKRI Gateway to Research (Innovate UK). Pure: every
body is a small inline sample shaped like the live response (checked against
the real sources in Dec 2026)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from app.discovery.open_sources import grants
from app.domain.open_sources import OpenSourceParseError

TODAY = date(2026, 12, 10)


def _json(payload) -> bytes:
    return json.dumps(payload).encode()


# ------------------------------------------------------------------ NIH RePORTER


def _nih_project(name, uei, *, org_type="FP", notice="2026-12-02T00:00:00", amount=314363):
    return {
        "appl_id": 11290215,
        "project_num": "1R43DA064707-01",
        "project_title": "Rapid identification of drugs of abuse",
        "activity_code": "R43",
        "award_amount": amount,
        "award_notice_date": notice,
        "agency_ic_admin": {"abbreviation": "NIDA"},
        "organization_type": {"name": "Domestic For-Profits", "code": org_type},
        "organization": {
            "org_name": name,
            "org_city": "HAYWARD",
            "org_state": "CA",
            "org_fips": "US",
            "primary_uei": uei,
            # Personal data in the same record; never kept.
        },
        "principal_investigators": [{"full_name": "Jane Doe"}],
    }


def test_nih_pages_post_one_paged_query_for_recent_sbir_sttr_awards():
    pages = grants.nih_pages(TODAY)
    assert len(pages) == grants.NIH_MAX_PAGES
    assert {p.query for p in pages} == {"small_business"}
    assert all(p.url == grants.NIH_URL and p.page_size == 500 for p in pages)
    first, second = (json.loads(p.json_body or b"") for p in pages[:2])
    assert first["criteria"]["activity_codes"] == ["R41", "R42", "R43", "R44"]
    assert first["criteria"]["award_notice_date"] == {
        "from_date": "2026-09-11",
        "to_date": "2026-12-10",
    }
    assert (first["offset"], second["offset"], first["limit"]) == (0, 500, 500)
    assert first["sort_field"] == "award_notice_date" and first["sort_order"] == "desc"


def test_nih_keeps_for_profit_organisations_once_each():
    body = _json(
        {
            "meta": {"total": 4},
            "results": [
                _nih_project("ONDAVIA, INC.", "DDKYWMBE1UD4"),
                _nih_project("ONDAVIA, INC.", "DDKYWMBE1UD4", notice="2026-11-01T00:00:00"),
                _nih_project("Some Foundation", "NP0000000000", org_type="NP"),
                _nih_project("", "EMPTY0000000"),
            ],
        }
    )
    parsed = grants.nih_parse(body, TODAY)
    assert parsed.raw_rows == 4 and len(parsed.entries) == 1
    entry = parsed.entries[0]
    assert (entry.source, entry.external_id, entry.company_name, entry.country, entry.region) == (
        "nih_reporter",
        "DDKYWMBE1UD4",
        "ONDAVIA, INC.",
        "US",
        "CA",
    )
    assert entry.domain is None
    assert entry.raw_data["award_notice_date"] == "2026-12-02"
    assert entry.raw_data["award_count"] == 2
    assert entry.raw_data["institute"] == "NIDA"
    assert "Jane Doe" not in json.dumps(entry.raw_data)


def test_nih_without_uei_falls_back_to_the_name():
    parsed = grants.nih_parse(_json({"results": [_nih_project("Acme  Bio LLC", None)]}), TODAY)
    assert parsed.entries[0].external_id == "acme bio llc"


@pytest.mark.parametrize("body", [b"not json", _json({"message": "error"}), _json([])])
def test_nih_rejects_an_unexpected_body(body):
    with pytest.raises(OpenSourceParseError):
        grants.nih_parse(body, TODAY)


# ------------------------------------------------------------------ Innovate UK


def _ms(day: str) -> int:
    # GtR dates are UK midnight: 23:00 UTC the day before in summer.
    return int(datetime.fromisoformat(f"{day}T00:00:00+01:00").timestamp() * 1000)


def _gtr_project(participants, *, start="2026-07-01", funder="Innovate UK", ref="10191109"):
    return {
        "id": "773A978C",
        "title": "Next-Generation Industrial Steam Boiler",
        "grantCategory": "Investment Accelerator",
        "leadFunder": funder,
        "identifiers": {"identifier": [{"value": ref, "type": "RCUK"}]},
        "links": {
            "link": [
                {"rel": "LEAD_ORG", "href": "http://gtr.ukri.org/x", "start": None},
                {"rel": "FUND", "href": "http://gtr.ukri.org/f", "start": _ms(start)},
            ]
        },
        "participantValues": {
            "participant": [
                {
                    "organisationId": org_id,
                    "organisationName": name,
                    "role": "LEAD_PARTICIPANT",
                    "projectCost": 967085.0,
                    "grantOffer": grant,
                }
                for org_id, name, grant in participants
            ]
        },
    }


def test_gtr_pages_page_through_innovate_uk_projects_newest_first():
    pages = grants.gtr_pages(TODAY)
    assert len(pages) == grants.GTR_MAX_PAGES
    assert {p.query for p in pages} == {"innovate_uk"}
    assert all(p.page_size == 100 and p.json_body is None for p in pages)
    assert pages[0].url == (
        "https://gtr.ukri.org/gtr/api/projects.json?q=Innovate+UK&f=pro.lf&sf=pro.sd&so=D&s=100&p=1"
    )
    assert pages[-1].url.endswith(f"&p={grants.GTR_MAX_PAGES}")


def test_gtr_keeps_company_participants_only():
    body = _json(
        {
            "page": 1,
            "totalSize": 2,
            "project": [
                _gtr_project(
                    [
                        ("ORG-1", "THERMALCYCLONES LTD", 676960.0),
                        ("ORG-2", "UNIVERSITY COLLEGE LONDON", 186230.25),
                        ("ORG-3", "Manor Farm Chedworth", 9000.0),
                        ("ORG-4", "ROYAL FREE LONDON NHS FOUNDATION TRUST LIMITED", 5.0),
                        ("ORG-5", "BioscienZ BV", 1000.0),
                        ("ORG-6", "IMPACT OF WE CIC", 1000.0),
                    ]
                ),
                _gtr_project(
                    [("ORG-1", "THERMALCYCLONES LTD", 1000.0)], start="2026-06-01", ref="2"
                ),
            ],
        }
    )
    parsed = grants.gtr_parse(body, TODAY)
    assert parsed.raw_rows == 2
    by_id = {e.external_id: e for e in parsed.entries}
    assert set(by_id) == {"ORG-1", "ORG-5"}
    thermal = by_id["ORG-1"]
    assert (thermal.source, thermal.company_name, thermal.country, thermal.domain) == (
        "innovate_uk",
        "THERMALCYCLONES LTD",
        "GB",
        None,
    )
    assert thermal.industry_hint == "Innovate UK Investment Accelerator"
    assert thermal.raw_data["start_date"] == "2026-07-01"
    assert thermal.raw_data["project_ref"] == "10191109"
    assert thermal.raw_data["grant_offer_gbp"] == 677960.0
    assert thermal.raw_data["project_count"] == 2
    assert by_id["ORG-5"].country == ""  # a foreign partner; GtR gives no address


def test_gtr_drops_old_projects_and_other_funders_but_keeps_future_starts():
    body = _json(
        {
            "project": [
                _gtr_project([("OLD", "OLD CO LTD", 1.0)], start="2024-01-01"),
                _gtr_project([("EPSRC", "OTHER LTD", 1.0)], funder="EPSRC"),
                _gtr_project([("SOON", "SOON LTD", 1.0)], start="2027-02-01"),
            ]
        }
    )
    parsed = grants.gtr_parse(body, TODAY)
    assert [e.external_id for e in parsed.entries] == ["SOON"]
    assert parsed.raw_rows == 3


def test_gtr_fund_start_reads_uk_midnight_as_that_day():
    winter = {"links": {"link": [{"rel": "FUND", "start": _ms("2026-01-01") + 3_600_000}]}}
    summer = {"links": {"link": [{"rel": "FUND", "start": _ms("2026-07-01")}]}}
    assert grants._fund_start(summer) == date(2026, 7, 1)
    assert grants._fund_start(winter) == date(2026, 1, 1)
    assert datetime.fromtimestamp(_ms("2026-07-01") / 1000, tz=UTC).day == 30
    assert grants._fund_start({"links": {"link": []}}) is None


@pytest.mark.parametrize("body", [b"<xml/>", _json({"text": "Unable to find"}), _json([])])
def test_gtr_rejects_an_unexpected_body(body):
    with pytest.raises(OpenSourceParseError):
        grants.gtr_parse(body, TODAY)


def test_specs_pin_one_host_each():
    specs = (grants.NIH_SMALL_BUSINESS, grants.INNOVATE_UK_GRANTS)
    assert [(s.source, s.host) for s in specs] == [
        ("nih_reporter", "api.reporter.nih.gov"),
        ("innovate_uk", "gtr.ukri.org"),
    ]
    for spec in specs:
        assert all(page.url.startswith(f"https://{spec.host}/") for page in spec.pages(TODAY))
