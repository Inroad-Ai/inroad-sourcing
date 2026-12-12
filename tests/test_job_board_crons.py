"""jobboard-deutschland.de (direct) and Work in Luxembourg (Olostep) crons.
Samples are shaped like the live pages (Dec 2026); no network."""

from __future__ import annotations

from datetime import date

import pytest

from app.core.settings import settings
from app.discovery.open_sources import job_boards
from app.domain.api_quota import QuotaRule
from app.domain.olostep import OlostepRejected
from app.domain.open_sources import OpenSourceParseError
from app.jobs import job_board_olostep as lu_job

TODAY = date(2026, 12, 11)

DE_PAGE = (
    "<html>jobboard-deutschland "
    '<a href="https://www.jobboard-deutschland.de/jobs/finanzen-und-steuer/?p=2">2</a>'
    '<a class="x" href="https://www.jobboard-deutschland.de/job/26827402/teamleiter/" '
    'target="_self" '
    'title="Teamleiter Forderungsmanagement (m/w/d) bei ZESAR GmbH in Köln"><h2>T</h2></a>'
    '<a class="x" href="https://www.jobboard-deutschland.de/job/26827403/buchhalter/" '
    'target="_self" '
    'title="Buchhalter (m/w/d) bei ZESAR GmbH in Köln"><h2>B</h2></a>'
    '<a class="x" href="https://www.jobboard-deutschland.de/job/1/x/" target="_self" '
    'title="Controller (m/w/d) bei Muster &amp; Co. KG"><h2>C</h2></a>'
    "</html>"
)

LU_MARKDOWN = """620
matching offers
Centre Hospitalier de Luxembourg
Infirmier en pédiatrie (m/f/x)
Fixed-term contract•Posted 7d ago
**Université du Luxembourg**
##### Software Developer - Full-Stack (m/f)
Fixed-term contract • Posted 7d ago
Centre Hospitalier de Luxembourg
[Educateur gradué (m/f/x)](https://jobs.workinluxembourg.com/offers/1)
Permanent contract•Posted 1d ago
1
(current)
"""


def test_de_pages_read_the_newest_pages_of_each_category_within_quota():
    pages = job_boards.de_pages(TODAY)
    assert len(pages) == len(job_boards.DE_CATEGORIES) * job_boards.DE_PAGES_PER_CATEGORY
    assert all("/stellenanzeigen/" not in p.url for p in pages)  # disallowed by robots.txt
    assert job_boards.JOBBOARD_DEUTSCHLAND.quotas == (QuotaRule(60, "day"),)
    assert len(pages) <= 60


def test_de_parse_keeps_one_lead_per_employer_with_city_and_jobs():
    parsed = job_boards.de_parse(DE_PAGE.encode(), TODAY)
    assert parsed.raw_rows == 3
    by_name = {e.company_name: e for e in parsed.entries}
    zesar = by_name["ZESAR GmbH"]
    assert (zesar.country, zesar.region, zesar.industry_hint) == (
        "DE",
        "Köln",
        "finanzen-und-steuer",
    )
    assert zesar.raw_data["jobs"] == [
        "Teamleiter Forderungsmanagement (m/w/d)",
        "Buchhalter (m/w/d)",
    ]
    assert by_name["Muster & Co. KG"].region is None


def test_de_parse_rejects_a_foreign_page():
    with pytest.raises(OpenSourceParseError):
        job_boards.de_parse(b"<html>blocked</html>", TODAY)


def test_lu_parse_reads_employer_title_and_contract_from_rendered_text():
    entries = {e.company_name: e for e in job_boards.lu_parse(LU_MARKDOWN)}
    assert set(entries) == {"Centre Hospitalier de Luxembourg", "Université du Luxembourg"}
    chl = entries["Centre Hospitalier de Luxembourg"]
    assert chl.country == "LU"
    assert chl.raw_data["jobs"] == [
        {"title": "Infirmier en pédiatrie (m/f/x)", "contract": "Fixed-term contract"},
        {"title": "Educateur gradué (m/f/x)", "contract": "Permanent contract"},
    ]
    assert entries["Université du Luxembourg"].raw_data["jobs"][0]["title"] == (
        "Software Developer - Full-Stack (m/f)"
    )


class _FakeClient:
    renders: list[str] = []

    def __init__(self, **kwargs):
        pass

    async def scrape(self, url):
        _FakeClient.renders.append(url)
        if url.endswith("page=1"):
            raise OlostepRejected("scrape returned no markdown")
        return LU_MARKDOWN

    async def aclose(self):
        return None


class _FakeRedis:
    def __init__(self):
        self.members: set[str] = set()

    async def smismember(self, key, values):
        return [int(v in self.members) for v in values]

    async def sadd(self, key, *values):
        self.members.update(values)

    async def expire(self, key, seconds):
        return True


class _PagedClient:
    """Page 0 always holds the same offers; page 1 a different set."""

    renders: list[str] = []
    page1 = LU_MARKDOWN.replace("Centre Hospitalier", "Hôpital Kirchberg")

    def __init__(self, **kwargs):
        pass

    async def scrape(self, url):
        _PagedClient.renders.append(url)
        if url.endswith("page=0"):
            return LU_MARKDOWN
        if url.endswith("page=1"):
            return _PagedClient.page1
        return LU_MARKDOWN  # page 2+: nothing new

    async def aclose(self):
        return None


def _patch_lu(monkeypatch, stored):
    async def fake_store(entries):
        stored.extend(entries)
        return len(entries)

    async def fake_refresh(entries):
        return 0

    _PagedClient.renders = []
    monkeypatch.setattr(settings, "workinluxembourg_jobs_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", type(settings.olostep_api_key)("k"))
    monkeypatch.setattr(lu_job, "OlostepClient", _PagedClient)
    monkeypatch.setattr(lu_job, "store_entries", fake_store)
    monkeypatch.setattr(lu_job, "_refresh", fake_refresh)


@pytest.mark.asyncio
async def test_lu_job_reads_on_only_while_pages_hold_new_offers(monkeypatch):
    stored: list = []
    _patch_lu(monkeypatch, stored)
    redis = _FakeRedis()
    await lu_job.workinluxembourg_jobs_job({"redis": redis})
    # page 0 and page 1 are new; page 2 repeats seen offers, so the run stops there
    assert [u.rsplit("=", 1)[1] for u in _PagedClient.renders] == ["0", "1", "2"]
    assert "Hôpital Kirchberg de Luxembourg" in {e.company_name for e in stored}


@pytest.mark.asyncio
async def test_lu_job_costs_one_render_when_nothing_is_new(monkeypatch):
    stored: list = []
    _patch_lu(monkeypatch, stored)
    redis = _FakeRedis()
    await lu_job.workinluxembourg_jobs_job({"redis": redis})
    stored.clear()
    _PagedClient.renders = []
    await lu_job.workinluxembourg_jobs_job({"redis": redis})
    assert len(_PagedClient.renders) == 1
    assert stored == []


@pytest.mark.asyncio
async def test_lu_job_stops_at_a_failed_render(monkeypatch):
    stored: list = []
    _patch_lu(monkeypatch, stored)
    monkeypatch.setattr(lu_job, "OlostepClient", _FakeClient)
    _FakeClient.renders = []
    await lu_job.workinluxembourg_jobs_job({"redis": _FakeRedis()})
    assert len(_FakeClient.renders) == 2  # page 1 failed: no guessing past it
    assert {e.company_name for e in stored} == {
        "Centre Hospitalier de Luxembourg",
        "Université du Luxembourg",
    }


@pytest.mark.asyncio
async def test_lu_job_does_nothing_without_a_key_or_flag(monkeypatch):
    def boom(**kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("built an Olostep client")

    monkeypatch.setattr(lu_job, "OlostepClient", boom)
    monkeypatch.setattr(settings, "workinluxembourg_jobs_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", type(settings.olostep_api_key)(""))
    await lu_job.workinluxembourg_jobs_job({})
    monkeypatch.setattr(settings, "workinluxembourg_jobs_enabled", False)
    await lu_job.workinluxembourg_jobs_job({})


def test_lu_parse_handles_raw_html_left_in_olostep_markdown():
    markdown = (
        "620\nmatching offers\nBanque Raiffeisen, Société Coopérative<h5>Business / Product "
        "Analyst Innovation (m/f/x)</h5>Permanent contract•Posted 2d ago\n"
    )
    entries = job_boards.lu_parse(markdown)
    assert [e.company_name for e in entries] == ["Banque Raiffeisen, Société Coopérative"]
    assert entries[0].raw_data["jobs"] == [
        {"title": "Business / Product Analyst Innovation (m/f/x)", "contract": "Permanent contract"}
    ]
