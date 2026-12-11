"""Founder and people sources (Wikidata, Entrepreneur First, Remotive,
Remote OK, crates.io, RubyGems) and the lead-enrichment parsers (YC pages,
HN hiring inboxes, RDAP). Inline samples shaped like the live answers
(checked Dec 2026); no network."""

from __future__ import annotations

import html
import json
from datetime import date

import pytest

from app.discovery import lead_enrichment as enrich
from app.discovery.open_sources import people_sources as ps
from app.domain.api_quota import QuotaRule
from app.domain.open_sources import OpenSourceParseError

TODAY = date(2026, 12, 10)


def test_wikidata_founders_keeps_companies_with_a_website():
    body = (
        b"item,name,website,founded,country,founders,ceo\n"
        b"http://www.wikidata.org/entity/Q1,Frost Giant Studios,https://frostgiant.com,2020,US,"
        b"Tim Morten|Tim Campbell,Tim Morten\n"
        b"http://www.wikidata.org/entity/Q2,No Site Co,,2021,GB,Jane Doe,\n"
    )
    parsed = ps.wikidata_parse(body, TODAY)
    assert parsed.raw_rows == 2 and len(parsed.entries) == 1
    lead = parsed.entries[0]
    assert (lead.external_id, lead.domain, lead.country) == ("Q1", "frostgiant.com", "US")
    assert lead.raw_data["founders"] == [
        {"name": "Tim Morten", "role": "founder"},
        {"name": "Tim Campbell", "role": "founder"},
    ]
    assert lead.raw_data["ceo"] == "Tim Morten"


def test_wikidata_query_excludes_non_companies_and_old_firms():
    query = ps.wikidata_query(TODAY)
    assert "wd:Q4830453" in query and "wd:Q163740" in query and "YEAR(?d) >= 2018" in query


def test_ef_portfolio_reads_founders_with_roles_and_no_profile_links():
    tile = (
        '<div class="tile__link" data-companyname="Tractable" data-featured="true" '
        'data-companyslug="tractable">Tractable</div>'
        "<a class='locationtag' href='x'>London</a>"
        '<div class="tile__description heading-xsml">AI for accident recovery.</div>'
        '<div class="meta__row__role text-xsml">Founding CEO</div>'
        '<div class="meta__row__founder noline text-xsml"> <a class="text-link" '
        'href="https://www.linkedin.com/in/x/">Alex Dalyac</a> </div>'
        '<div class="meta__row__role text-xsml">CTO</div>'
        '<div class="meta__row__founder noline text-xsml"> <a href="y">Razvan Ranca</a></div>'
    )
    parsed = ps.ef_parse(f"<html>joinef {tile}</html>".encode(), TODAY)
    lead = parsed.entries[0]
    assert (lead.external_id, lead.region) == ("tractable", "London")
    assert lead.raw_data["founders"] == [
        {"name": "Alex Dalyac", "role": "Founding CEO"},
        {"name": "Razvan Ranca", "role": "CTO"},
    ]
    assert "linkedin" not in json.dumps(lead.raw_data)


def test_remotive_and_remoteok_group_jobs_by_company_and_keep_attribution():
    remotive = json.dumps(
        {
            "jobs": [
                {"company_name": "Unio Digital", "title": "Dev", "url": "https://remotive.com/j/1"},
                {"company_name": "unio  digital", "title": "QA", "url": "https://remotive.com/j/2"},
            ]
        }
    ).encode()
    lead = ps.remotive_parse(remotive, TODAY).entries[0]
    assert len(lead.raw_data["jobs"]) == 2 and "Remotive" in lead.raw_data["attribution"]
    assert ps.REMOTIVE_JOBS.quotas == (QuotaRule(4, "day"),)

    remoteok = json.dumps(
        [
            {"legal": "API Terms of Service"},
            {"company": "Skydio", "position": "Engineer", "url": "https://remoteok.com/j/1"},
        ]
    ).encode()
    parsed = ps.remoteok_parse(remoteok, TODAY)
    assert parsed.raw_rows == 1 and parsed.entries[0].company_name == "Skydio"


def test_package_sources_keep_company_homepages_only():
    crates = json.dumps(
        {
            "crates": [
                {
                    "name": "rerun",
                    "homepage": "https://rerun.io",
                    "created_at": "2026-12-09T00:00:00Z",
                },
                {
                    "name": "x",
                    "homepage": "https://docs.rs/x",
                    "created_at": "2026-12-09T00:00:00Z",
                },
                {
                    "name": "y",
                    "homepage": "https://github.com/a/y",
                    "created_at": "2026-12-09T00:00:00Z",
                },
                {"name": "old", "homepage": "https://old.io", "created_at": "2020-01-01T00:00:00Z"},
            ]
        }
    ).encode()
    assert [e.domain for e in ps.crates_parse(crates, TODAY).entries] == ["rerun.io"]
    gems = json.dumps(
        [
            {"name": "webtranslateit", "homepage_uri": "https://webtranslateit.com"},
            {"name": "z", "homepage_uri": "https://rubygems.org/gems/z"},
        ]
    ).encode()
    assert [e.domain for e in ps.rubygems_parse(gems, TODAY).entries] == ["webtranslateit.com"]


@pytest.mark.parametrize(
    "parse", [ps.remotive_parse, ps.remoteok_parse, ps.crates_parse, ps.rubygems_parse]
)
def test_json_sources_reject_unexpected_bodies(parse):
    with pytest.raises(OpenSourceParseError):
        parse(b"<html>blocked</html>", TODAY)


# ---------------------------------------------------------------- enrichment parsers


def test_yc_page_gives_founders_names_and_titles():
    props = {
        "props": {
            "company": {
                "founders": [
                    {"full_name": "Andrew Seddon", "title": "Founder/CEO", "linkedin_url": "x"}
                ],
                "year_founded": 2012,
                "linkedin_url": "https://www.linkedin.com/company/circuithub",
            }
        }
    }
    page = f'<div data-page="{html.escape(json.dumps(props))}"></div>'
    facts = enrich.parse_yc_company(page)
    assert facts["founders"] == [{"name": "Andrew Seddon", "role": "Founder/CEO"}]
    assert facts["founded_year"] == 2012
    with pytest.raises(enrich.EnrichmentParseError):
        enrich.parse_yc_company("<html>no data</html>")


def test_hn_inboxes_keep_company_role_addresses_on_the_resolved_domain_only():
    text = (
        "Acme | Backend | Remote<p>Email jobs@acme.com or careers [at] acme [dot] com. "
        "Questions to jane.doe@acme.com, or hiring@other.com"
    )
    body = json.dumps({"id": 1, "text": html.escape(text)}).encode()
    assert enrich.hiring_inboxes(body, "acme.com") == ["jobs@acme.com", "careers@acme.com"]
    assert enrich.hn_item_id("https://news.ycombinator.com/item?id=41428115") == 41428115


def test_rdap_reads_dates_and_registrar_never_contacts():
    bootstrap = json.dumps({"services": [[["com", "net"], ["https://rdap.verisign.com/com/v1/"]]]})
    bases = enrich.rdap_bases(bootstrap.encode())
    assert enrich.rdap_url("acme.com", bases) == "https://rdap.verisign.com/com/v1/domain/acme.com"
    assert enrich.rdap_url("acme.zz", bases) is None
    record = {
        "objectClassName": "domain",
        "events": [
            {"eventAction": "registration", "eventDate": "2008-04-17T00:00:00Z"},
            {"eventAction": "expiration", "eventDate": "2029-04-17T00:00:00Z"},
        ],
        "entities": [
            {"roles": ["registrar"], "vcardArray": ["vcard", [["fn", {}, "text", "GoDaddy"]]]},
            {"roles": ["registrant"], "vcardArray": ["vcard", [["fn", {}, "text", "Jane Doe"]]]},
        ],
    }
    reg = enrich.parse_rdap(json.dumps(record).encode())
    assert (str(reg.created_on), str(reg.expires_on), reg.registrar) == (
        "2008-04-17",
        "2029-04-17",
        "GoDaddy",
    )
