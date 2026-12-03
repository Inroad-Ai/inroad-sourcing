"""Visa and relocation evidence beyond a single posting: Hacker News hiring
headers, the company's other postings and careers page, and the UK register
of licensed sponsors (parsed, stored, refreshed from gov.uk, used as a label
for UK postings only). No network: gov.uk is a mock transport."""

from __future__ import annotations

from datetime import date

import httpx
import pytest

from app.core.settings import settings
from app.db import uk_sponsors as uk_sponsors_db
from app.discovery import uk_sponsor_register as register
from app.discovery.visa_statement import Statement, header_visa
from app.domain.company_discovery import DiscoveryRequest
from app.jobs import refresh_uk_sponsor_register as register_job
from app.net.fetcher import SafeFetcher
from app.services import uk_sponsor_register
from tests.mock_transport import StreamingMockTransport, streaming_response
from tests.test_company_discovery import ROLES, FakeBoards, FakePages, _job, _service

CSV = (
    "Organisation Name,Town/City,County,Type & Rating,Route\n"
    " Monzo Bank Limited,London,,Worker (A rating),Skilled Worker\n"
    " BRANOS OXFORD LTD T/A LILO,Oxford,,Worker (A rating),Skilled Worker\n"
    ",Nowhere,,,\n"
)
PAGE = (
    '<a href="https://assets.publishing.service.gov.uk/media/abc/'
    'SP_-_Worker_and_Temporary_Worker_Web_Register_-_2026-10-30.csv">CSV</a>'
)


@pytest.mark.parametrize(
    ("header", "statement"),
    [
        ("Typify | AI Engineer | San Francisco | VISA | $80-120K", "offered"),
        ("Flow Traders | Research Engineer | Hong Kong | Visa | Relocation", "offered"),
        ("Metcor | AI Engineer | London, UK | hybrid | No visa sponsorship", "not_offered"),
        (
            "Sendery | iOS Engineer | Tokyo, Japan (no visa support, remote available)",
            "not_offered",
        ),
        ("Acme | Backend Engineer | Remote", "not_stated"),
    ],
)
def test_hacker_news_headers(header, statement):
    assert header_visa(header) is Statement(statement)


def test_register_rows_and_name_keys():
    rows = register.parse(CSV)
    assert [r.organisation_name for r in rows] == [
        "Monzo Bank Limited",
        "BRANOS OXFORD LTD T/A LILO",
    ]
    assert rows[0].name_keys == ("monzobank", "monzo")
    assert rows[1].name_keys == ("branosoxford", "lilo")
    assert register.name_keys("The Ltd") == ()
    url, published = register.find_csv(PAGE)
    assert url.endswith("2026-10-30.csv") and published == date(2026, 10, 30)


async def test_the_register_is_stored_whole_and_looked_up_by_key(db_session):
    await uk_sponsors_db.replace_register(
        db_session, rows=register.parse(CSV), register_date=date(2026, 10, 30)
    )
    assert await uk_sponsors_db.current_register_date(db_session) == date(2026, 10, 30)
    assert await uk_sponsors_db.is_licensed(db_session, name_keys=["monzo"])
    assert await uk_sponsors_db.is_licensed(db_session, name_keys=["lilo"])
    assert not await uk_sponsors_db.is_licensed(db_session, name_keys=["skyways"])


class _GovUk:
    def __init__(self):
        self.requested: list[str] = []
        self.transport = StreamingMockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        if url == register.PUBLICATION_URL:
            return streaming_response(
                200, content=PAGE.encode(), headers={"content-type": "text/html"}
            )
        if url.endswith(".csv"):
            return streaming_response(
                200, content=CSV.encode(), headers={"content-type": "text/csv"}
            )
        return streaming_response(404)


async def test_refresh_reads_only_a_newer_register():
    gov = _GovUk()
    stored = []

    async def store(rows, published):
        stored.append((len(rows), published))

    fetcher = SafeFetcher(register_job.POLICY, transport=gov.transport)
    fresh = await uk_sponsor_register.refresh(
        fetcher=fetcher, policy=register_job.POLICY, stored_date=date(2026, 10, 29), store=store
    )
    same = await uk_sponsor_register.refresh(
        fetcher=fetcher, policy=register_job.POLICY, stored_date=date(2026, 10, 30), store=store
    )
    await fetcher.aclose()
    assert (fresh.status, fresh.rows, same.status) == ("stored", 2, "unchanged")
    assert stored == [(2, date(2026, 10, 30))]
    assert sum(url.endswith(".csv") for url in gov.requested) == 1


async def test_the_register_cron_does_nothing_while_disabled(monkeypatch):
    monkeypatch.setattr(settings, "uk_sponsor_register_enabled", False)

    def boom(*args, **kwargs):
        raise AssertionError("must not fetch while disabled")

    monkeypatch.setattr(register_job, "SafeFetcher", boom)
    await register_job.refresh_uk_sponsor_register({})


async def _relocation_run(boards, *, pages=None, hn=None, licensed=()):
    async def hn_headers(domain):
        return (hn or {}).get(domain, [])

    async def uk_sponsor(keys):
        return any(k in licensed for k in keys)

    service, _ = _service(
        {'"Backend Engineer"': [_hit("acme"), _hit("beta")]},
        known={("ashby", "acme"): "acme.com", ("ashby", "beta"): "beta.co.uk"},
        boards=boards,
        pages=pages,
    )
    service._proof._hn_headers = hn_headers
    service._proof._uk_sponsor = uk_sponsor
    result = await service.run(DiscoveryRequest(roles=ROLES, relocation=True))
    return {c.domain: c for c in result.candidates}


def _hit(token):
    from app.domain.olostep import SearchHit

    return SearchHit(f"https://jobs.ashbyhq.com/{token}", token.title())


async def test_company_evidence_comes_from_other_postings_hn_and_the_careers_page():
    boards = FakeBoards(
        {
            "acme": [
                _job("1", "Backend Engineer"),
                _job("2", "Data Engineer", description="We offer visa sponsorship."),
            ],
            "beta": [_job("1", "Backend Engineer", locations=("London, UK",))],
        }
    )
    pages = FakePages(
        sites={
            "beta.co.uk": [
                ("https://beta.co.uk/careers", "<p>A relocation package is included.</p>", True)
            ]
        }
    )
    found = await _relocation_run(
        boards,
        pages=pages,
        hn={"beta.co.uk": [("Beta | Backend | London | No visa sponsorship", "https://hn/1")]},
        licensed=("beta",),
    )
    acme, beta = found["acme.com"], found["beta.co.uk"]
    assert (acme.company_visa, acme.uk_licensed_sponsor) == ("offered", None)
    assert (beta.company_visa, beta.company_relocation) == ("not_offered", "offered")
    # A UK posting: the register is checked, as a label.
    assert beta.uk_licensed_sponsor is True


async def test_no_evidence_is_read_unless_the_request_is_for_relocation():
    boards = FakeBoards(
        {"acme": [_job("1", "Backend Engineer", description="Visa sponsorship offered.")]}
    )
    service, _ = _service(
        {'"Backend Engineer"': [_hit("acme")]},
        known={("ashby", "acme"): "acme.com"},
        boards=boards,
    )
    [acme] = (await service.run(DiscoveryRequest(roles=ROLES))).candidates
    assert acme.company_visa == "not_stated"
