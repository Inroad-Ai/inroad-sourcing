"""Founder and people sources (Wikidata, Remotive, Remote OK) and the
lead-enrichment parsers (YC pages, HN hiring inboxes). Inline samples shaped like the live answers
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


@pytest.mark.parametrize("parse", [ps.remotive_parse, ps.remoteok_parse])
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
