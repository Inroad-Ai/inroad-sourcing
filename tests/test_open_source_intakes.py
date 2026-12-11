"""Free open-data intakes (app/discovery/open_sources/, the generic service
and the cron table). No real network: every body is a small inline sample
shaped like the live response (checked against the real APIs in Dec 2026)."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date

import httpx
import pytest

from app.core.settings import settings
from app.discovery.open_sources import ALL_SOURCES, funding, platforms, registers, regulators
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs import open_source_intakes, worker
from app.jobs.register_common import API_POLICY
from app.net.fetcher import SafeFetcher
from app.services import open_source_intake
from tests.mock_transport import StreamingMockTransport, streaming_response

TODAY = date(2026, 12, 10)


def _json(payload) -> bytes:
    return json.dumps(payload).encode()


def _zip(name: str, content: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, content)
    return buffer.getvalue()


async def _no_sleep(_: float) -> None:
    return None


class _Store:
    def __init__(self) -> None:
        self.entries: list[RegisterEntry] = []

    async def __call__(self, entries: list[RegisterEntry]) -> int:
        self.entries.extend(entries)
        return len(entries)


# ------------------------------------------------------------------ parsers


def test_brreg_keeps_active_units_and_their_website():
    body = _json(
        {
            "page": {"totalElements": 3},
            "_embedded": {
                "enheter": [
                    {
                        "organisasjonsnummer": "938912777",
                        "navn": "74 LABS AS",
                        "hjemmeside": "www.74labs.no",
                        "naeringskode1": {"kode": "62.100"},
                        "forretningsadresse": {"kommune": "OSLO"},
                    },
                    {"organisasjonsnummer": "1", "navn": "Bust AS", "konkurs": True},
                    {"organisasjonsnummer": "2", "navn": "Closing AS", "underAvvikling": True},
                ]
            },
        }
    )
    parsed = registers.brreg_parse(body, TODAY)
    assert parsed.raw_rows == 3 and len(parsed.entries) == 1
    entry = parsed.entries[0]
    assert (entry.external_id, entry.country, entry.region, entry.domain) == (
        "938912777",
        "NO",
        "OSLO",
        "74labs.no",
    )


def test_brreg_page_with_no_matches_is_empty_not_an_error():
    assert registers.brreg_parse(_json({"page": {"totalElements": 0}}), TODAY).entries == []


def test_prh_skips_companies_in_liquidation_and_reads_the_website_object():
    body = _json(
        {
            "totalResults": 2,
            "companies": [
                {
                    "businessId": {"value": "3637397-6"},
                    "names": [
                        {"name": "Old Name Oy", "endDate": "2026-01-01"},
                        {"name": "Clausal Computing Oy"},
                    ],
                    "mainBusinessLine": {"type": "62100"},
                    "website": {"url": "https://clausal.fi"},
                    "addresses": [{"postOffices": [{"city": "ESBO"}]}],
                    "companySituations": [],
                },
                {
                    "businessId": {"value": "1"},
                    "names": [{"name": "Gone Oy"}],
                    "companySituations": [{"type": "KONK"}],
                },
            ],
        }
    )
    parsed = registers.prh_parse(body, TODAY)
    assert [(e.company_name, e.domain, e.region) for e in parsed.entries] == [
        ("Clausal Computing Oy", "clausal.fi", "ESBO"),
    ]


def test_ares_keeps_czech_live_entities_only():
    body = _json(
        {
            "pocetCelkem": 3,
            "ekonomickeSubjekty": [
                {
                    "ico": "12345678",
                    "obchodniJmeno": "TANGO software, s.r.o.",
                    "sidlo": {"kodStatu": "CZ", "nazevObce": "Praha"},
                    "czNace": ["62010"],
                },
                {
                    "icoId": "ARES_00361264",
                    "obchodniJmeno": "Foreign Kft.",
                    "sidlo": {"kodStatu": "HU"},
                },
                {
                    "ico": "87654321",
                    "obchodniJmeno": "Dead s.r.o.",
                    "sidlo": {"kodStatu": "CZ"},
                    "datumZaniku": "2020-01-01",
                },
            ],
        }
    )
    parsed = registers.ares_parse(body, TODAY)
    assert [(e.external_id, e.region) for e in parsed.entries] == [("12345678", "Praha")]


def test_ares_pages_post_a_json_body():
    page = registers.ares_pages(TODAY)[0]
    assert json.loads(page.json_body) == {"obchodniJmeno": "software", "pocet": 100, "start": 0}


def test_estonia_keeps_recent_registered_tech_names():
    header = "nimi;ariregistri_kood;ettevotja_staatus;ettevotja_esmakande_kpv;asukoha_ehak_tekstina"
    rows = [
        "1100 Software OÜ;17000001;R;01.11.2026;Tallinn",
        "Old Software OÜ;10000001;R;01.01.2010;Tallinn",
        "YYyachts OÜ;17578312;R;18.08.2026;Tallinn",
        "Deleted Data OÜ;17000002;K;01.11.2026;Tartu",
    ]
    body = _zip("ettevotja_rekvisiidid__lihtandmed.csv", "\n".join([header, *rows]))
    parsed = registers.ariregister_parse(body, TODAY)
    assert parsed.raw_rows == 4
    assert [(e.company_name, e.country) for e in parsed.entries] == [("1100 Software OÜ", "EE")]


def test_gleif_keeps_new_active_general_tech_entities():
    def record(lei, name, *, category="GENERAL", status="ACTIVE", issued="2026-12-09T22:19:38Z"):
        return {
            "attributes": {
                "lei": lei,
                "entity": {
                    "legalName": {"name": name},
                    "category": category,
                    "status": status,
                    "headquartersAddress": {"city": "Berlin", "country": "DE"},
                },
                "registration": {"initialRegistrationDate": issued},
            }
        }

    body = _json(
        {
            "data": [
                record("L1", "Micro Systems Engineering GmbH"),
                record("L2", "Schaaf Beheer B.V."),  # not tech-looking
                record("L3", "Cloud Fund I", category="FUND"),  # a fund
                record("L4", "Data Labs GmbH", issued="2026-01-01T00:00:00Z"),  # too old
            ]
        }
    )
    parsed = funding.gleif_parse(body, TODAY)
    assert [(e.external_id, e.country, e.region) for e in parsed.entries] == [
        ("L1", "DE", "Berlin")
    ]


def test_cordis_merges_projects_per_sme_and_keeps_its_website():
    header = (
        '"projectID";"projectAcronym";"organisationID";"vatNumber";"name";"SME";'
        '"activityType";"city";"country";"organizationURL";"ecContribution"'
    )
    rows = [
        '"1";"SolDAC";"912";"ESB1";"LOMARTOV SL";"true";"PRC";"BURJASSOT";"ES";"https://www.lomartov.com";"299250"',
        '"2";"Other";"912";"ESB1";"LOMARTOV SL";"true";"PRC";"BURJASSOT";"ES";"";"100"',
        '"3";"Uni";"999";"";"Big University";"false";"HES";"X";"DE";"";"1"',
    ]
    body = _zip("organization.csv", "\n".join([header, *rows]))
    parsed = funding.cordis_parse(body, TODAY)
    assert len(parsed.entries) == 1
    entry = parsed.entries[0]
    assert (entry.external_id, entry.domain, entry.country) == ("912", "lomartov.com", "ES")
    assert entry.raw_data["projects"] == ["Other", "SolDAC"]
    assert entry.raw_data["eu_contribution_eur"] == 299350.0


def test_usaspending_one_lead_per_recipient():
    body = _json(
        {
            "results": [
                {"Recipient Name": "ZEUS AI, INC.", "Recipient UEI": "UEI1", "Award Amount": 10},
                {"Recipient Name": "ZEUS AI, INC.", "Recipient UEI": "UEI1", "Award Amount": 20},
                {"Recipient Name": "Other LLC", "Recipient UEI": None},
            ]
        }
    )
    parsed = funding.usaspending_parse(body, TODAY)
    assert sorted(e.external_id for e in parsed.entries) == ["UEI1", "other llc"]


def test_clinicaltrials_groups_trials_by_sponsor():
    def study(nct, sponsor, country):
        return {
            "protocolSection": {
                "identificationModule": {"nctId": nct},
                "sponsorCollaboratorsModule": {"leadSponsor": {"name": sponsor}},
                "contactsLocationsModule": {"locations": [{"country": country}]},
            }
        }

    body = _json(
        {"studies": [study("N1", "Acme Bio", "France"), study("N2", "acme  bio", "Spain")]}
    )
    parsed = regulators.ct_parse(body, TODAY)
    assert len(parsed.entries) == 1
    assert parsed.entries[0].raw_data == {
        "trials": ["N1", "N2"],
        "trial_countries": ["France", "Spain"],
    }


def test_fda_groups_clearances_and_treats_not_found_as_empty():
    body = _json(
        {
            "results": [
                {
                    "applicant": "Brightheart",
                    "country_code": "FR",
                    "city": "Paris",
                    "k_number": "K1",
                },
                {"applicant": "Brightheart", "country_code": "FR", "k_number": "K2"},
            ]
        }
    )
    parsed = regulators.fda_parse(body, TODAY)
    assert [(e.company_name, e.country, len(e.raw_data["clearances"])) for e in parsed.entries] == [
        ("Brightheart", "FR", 2)
    ]
    assert regulators.fda_parse(_json({"error": {"code": "NOT_FOUND"}}), TODAY).entries == []


def test_ted_reads_winner_names_in_one_language():
    body = _json(
        {
            "notices": [
                {
                    "publication-number": "831868-2026",
                    "winner-country": ["SVN"],
                    "winner-name": {"slv": ["TALPAS d.o.o."], "eng": ["TALPAS Ltd"]},
                },
                {"publication-number": "2", "winner-name": {}},
            ]
        }
    )
    parsed = regulators.ted_parse(body, TODAY)
    assert [(e.company_name, e.raw_data["winner_country_alpha3"]) for e in parsed.entries] == [
        ("TALPAS d.o.o.", "SVN")
    ]


def test_itunes_keeps_recent_apps_whose_seller_has_a_website():
    body = _json(
        {
            "results": [
                {
                    "artistId": 1,
                    "sellerName": "More Clues LLC",
                    "sellerUrl": "https://moreclues.com",
                    "releaseDate": "2026-06-01T00:00:00Z",
                    "primaryGenreName": "Games",
                },
                {"artistId": 2, "sellerName": "No Site", "releaseDate": "2026-06-01T00:00:00Z"},
                {
                    "artistId": 3,
                    "sellerName": "Old App Co",
                    "sellerUrl": "https://old.example",
                    "releaseDate": "2015-01-01T00:00:00Z",
                },
            ]
        }
    )
    parsed = platforms.itunes_parse(body, TODAY)
    assert [(e.external_id, e.domain) for e in parsed.entries] == [("1", "moreclues.com")]


def test_whoisds_keeps_brand_like_startup_domains():
    body = _zip(
        "domain-names.txt",
        "\n".join(
            [
                "trontis.dev",
                "amalfi.my.id",
                "4235.am",
                "debtteacher.xyz",
                "a1b2c3d4.ai",
                "go-fast.io",
            ]
        ),
    )
    parsed = platforms.whoisds_parse(body, TODAY)
    assert [e.domain for e in parsed.entries] == ["trontis.dev", "go-fast.io"]


def test_whoisds_asks_for_yesterdays_list():
    assert platforms.whoisds_pages(TODAY)[0].url.endswith(
        "/MjAyNi0xMi0wOS56aXA=/nrd"
    )  # 2026-12-09.zip


@pytest.mark.parametrize(
    "parse",
    [
        registers.brreg_parse,
        registers.prh_parse,
        registers.ares_parse,
        funding.gleif_parse,
        funding.usaspending_parse,
        regulators.ct_parse,
        regulators.ted_parse,
        platforms.itunes_parse,
    ],
)
def test_json_parsers_reject_an_unexpected_body(parse):
    with pytest.raises(OpenSourceParseError):
        parse(b"<html>blocked</html>", TODAY)


@pytest.mark.parametrize(
    "parse", [registers.ariregister_parse, funding.cordis_parse, platforms.whoisds_parse]
)
def test_archive_parsers_reject_a_non_zip_body(parse):
    with pytest.raises(OpenSourceParseError):
        parse(b"not a zip", TODAY)


# ------------------------------------------------------------------ service


def _spec(pages, parse) -> OpenSource:
    return OpenSource(
        source="test_source",
        host="api.example.com",
        licence="test",
        pages=lambda today: pages,
        parse=parse,
    )


def _rows(n: int, prefix: str) -> ParsedPage:
    return ParsedPage(
        [
            RegisterEntry(
                source="test_source", external_id=f"{prefix}{i}", company_name="X", country="US"
            )
            for i in range(n)
        ],
        n,
    )


@pytest.mark.asyncio
async def test_service_pages_until_a_short_page_and_dedupes():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return streaming_response(200, content=request.url.params["n"].encode())

    pages = [
        Page(url=f"https://api.example.com/q?n={n}", query="q", page_size=2) for n in (2, 1, 2)
    ]
    spec = _spec(pages, lambda body, today: _rows(int(body), "id"))
    store = _Store()
    fetcher = SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler))
    outcome = await open_source_intake.run(
        spec, fetcher=fetcher, policy=API_POLICY, store=store, today=TODAY, sleep=_no_sleep
    )
    await fetcher.aclose()
    assert len(seen) == 2  # the short second page ends the query
    assert (outcome.requests, outcome.failed, outcome.found, outcome.stored) == (2, 0, 2, 2)


@pytest.mark.asyncio
async def test_service_runs_unnamed_pages_independently_and_survives_a_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["n"] == "bad":
            return streaming_response(503, content=b"busy")
        return streaming_response(200, content=request.url.params["n"].encode())

    pages = [Page(url=f"https://api.example.com/s?n={n}") for n in ("a", "bad", "b")]
    spec = _spec(pages, lambda body, today: _rows(1, body.decode()))
    store = _Store()
    fetcher = SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler))
    outcome = await open_source_intake.run(
        spec, fetcher=fetcher, policy=API_POLICY, store=store, today=TODAY, sleep=_no_sleep
    )
    await fetcher.aclose()
    assert (outcome.requests, outcome.failed, outcome.found) == (3, 1, 2)
    assert sorted(e.external_id for e in store.entries) == ["a0", "b0"]


@pytest.mark.asyncio
async def test_service_refuses_a_host_other_than_the_sources():
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not be reached
        raise AssertionError("fetched a host outside the source")

    spec = _spec([Page(url="https://evil.example.org/x")], lambda body, today: _rows(1, "x"))
    store = _Store()
    fetcher = SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler))
    outcome = await open_source_intake.run(
        spec, fetcher=fetcher, policy=API_POLICY, store=store, today=TODAY, sleep=_no_sleep
    )
    await fetcher.aclose()
    assert (outcome.failed, outcome.found, store.entries) == (1, 0, [])


# ------------------------------------------------------------------ crons


def test_every_source_has_one_cron_with_its_own_job_id_and_flag():
    schedules = open_source_intakes.SCHEDULES
    assert {s.spec.source for s in schedules} == {s.source for s in ALL_SOURCES}
    assert len({s.job_id for s in schedules}) == len(schedules)
    for schedule in schedules:
        assert getattr(settings, schedule.flag) is False  # off by default
        assert schedule.spec.source in set(RegisterSource)


def test_worker_registers_every_open_source_cron():
    ids = {c.job_id for c in worker.WorkerSettings.cron_jobs}
    names = [c.name for c in worker.WorkerSettings.cron_jobs]
    assert {s.job_id for s in open_source_intakes.SCHEDULES} <= ids
    assert len(names) == len(set(names))


@pytest.mark.asyncio
async def test_a_disabled_job_does_nothing(monkeypatch):
    called = False

    async def fake_run(*args, **kwargs):  # pragma: no cover - must not be reached
        nonlocal called
        called = True

    monkeypatch.setattr(open_source_intake, "run", fake_run)
    for schedule in open_source_intakes.SCHEDULES:
        await open_source_intakes.make_job(schedule)({})
    assert called is False


# ------------------------------------------------------------------ database


@pytest.mark.asyncio
async def test_a_source_provided_domain_is_stored_with_the_lead(db_session):
    from sqlalchemy import select

    from app.db import register_discoveries as register_db
    from app.models.register_discovery import RegisterDiscovery

    entry = RegisterEntry(
        source=RegisterSource.NORWAY_BRREG,
        external_id="938912777",
        company_name="74 LABS AS",
        country="NO",
        domain="74labs.no",
    )
    assert await register_db.insert_batch(db_session, [entry, entry]) == 1
    row = await db_session.scalar(
        select(RegisterDiscovery).where(RegisterDiscovery.external_id == "938912777")
    )
    assert (row.source, row.domain, row.processed) == ("norway_brreg", "74labs.no", False)


@pytest.mark.asyncio
async def test_service_survives_a_connection_dropped_mid_body():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["n"] == "drop":
            raise httpx.RemoteProtocolError("peer closed connection", request=request)
        return streaming_response(200, content=request.url.params["n"].encode())

    pages = [Page(url=f"https://api.example.com/s?n={n}") for n in ("a", "drop", "b")]
    spec = _spec(pages, lambda body, today: _rows(1, body.decode()))
    store = _Store()
    fetcher = SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler))
    outcome = await open_source_intake.run(
        spec, fetcher=fetcher, policy=API_POLICY, store=store, today=TODAY, sleep=_no_sleep
    )
    await fetcher.aclose()
    assert (outcome.requests, outcome.failed, outcome.found) == (3, 1, 2)
