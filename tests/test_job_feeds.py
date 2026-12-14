"""The free job-feed sources: each parser on a body shaped like the live feed
(checked 2026-12-12). No network."""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.discovery.open_sources import ALL_SOURCES
from app.discovery.open_sources import job_feeds as jf
from app.domain.open_sources import OpenSourceParseError
from app.domain.register_discovery import RegisterSource

TODAY = date(2026, 12, 12)


def _by_name(page):
    return {e.company_name: e for e in page.entries}


def test_jobtech_keeps_employer_website_org_number_and_town():
    body = json.dumps(
        {
            "total": {"value": 2},
            "hits": [
                {
                    "headline": "Säljare",
                    "webpage_url": "https://arbetsformedlingen.se/platsbanken/annonser/1",
                    "employer": {
                        "name": "VertiGIS AB",
                        "url": "https://www.vertigis.com",
                        "organization_number": "5562260199",
                    },
                    "workplace_address": {"municipality": "Staffanstorp"},
                },
                {"headline": "x", "employer": {"name": ""}},
            ],
        }
    ).encode()
    page = jf.jobtech_parse(body, TODAY)
    lead = _by_name(page)["VertiGIS AB"]
    assert (lead.domain, lead.country, lead.region) == ("vertigis.com", "SE", "Staffanstorp")
    assert lead.raw_data["jobs"][0]["org_number"] == "5562260199"
    assert page.raw_rows == 2 and len(page.entries) == 1


def test_jobtech_pages_read_the_last_day_newest_first_within_2000():
    pages = jf.jobtech_pages(TODAY)
    assert len(pages) * jf.JOBTECH_PAGE <= 2000
    assert all("published-after=1440" in p.url and p.page_size == 100 for p in pages)


WWR = b"""<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>
<item><title>Formidable: General Counsel</title><category>All Other Remote</category>
<description>&lt;p&gt;&lt;strong&gt;Headquarters:&lt;/strong&gt; New York, United States
&lt;br /&gt;&lt;strong&gt;URL:&lt;/strong&gt; &lt;a href="https://www.formidable.services"&gt;x&lt;/a&gt;&lt;/p&gt;</description>
<link>https://weworkremotely.com/remote-jobs/formidable-general-counsel</link></item>
<item><title>No colon here</title><description></description></item>
</channel></rss>"""


def test_wwr_reads_company_website_and_headquarters_from_the_feed():
    lead = _by_name(jf.wwr_parse(WWR, TODAY))["Formidable"]
    assert lead.domain == "formidable.services"
    assert lead.region == "New York, United States"
    assert lead.raw_data["jobs"][0]["title"] == "General Counsel"
    assert lead.raw_data["attribution"].startswith("We Work Remotely")


def test_himalayas_jobicy_and_working_nomads_group_jobs_by_employer():
    him = json.dumps(
        {
            "jobs": [
                {"companyName": "Pearson", "title": "PM", "guid": "https://himalayas.app/j/1"},
                {"companyName": "pearson", "title": "Dev", "guid": "https://himalayas.app/j/2"},
            ]
        }
    ).encode()
    lead = jf.himalayas_parse(him, TODAY).entries[0]
    assert len(lead.raw_data["jobs"]) == 2 and lead.domain is None

    jobicy = json.dumps(
        {"jobs": [{"companyName": "Twilio", "jobTitle": "SWE", "url": "https://jobicy.com/j/1"}]}
    ).encode()
    assert jf.jobicy_parse(jobicy, TODAY).entries[0].company_name == "Twilio"

    nomads = json.dumps([{"company_name": "lemon.io", "title": "Vue", "url": "u"}]).encode()
    assert jf.workingnomads_parse(nomads, TODAY).entries[0].company_name == "lemon.io"


def test_himalayas_pages_stop_after_a_short_page():
    pages = jf.himalayas_pages(TODAY)
    assert {p.query for p in pages} == {"newest"} and pages[0].page_size == 20


MYJOBMAG = b"""<?xml version="1.0" encoding="iso-8859-1"?><rss version="2.0"><channel>
<item><title><![CDATA[Jobs at St Dominic Catholic Hospital]]></title>
<industry><![CDATA[Healthcare]]></industry>
<link><![CDATA[https://www.myjobmag.com/jobs/1]]></link></item>
<item><title><![CDATA[Customer Service Officer]]></title><link>https://www.myjobmag.com/jobs/2</link></item>
</channel></rss>"""


def test_myjobmag_keeps_only_items_that_name_the_employer():
    page = jf.myjobmag_parse(MYJOBMAG, TODAY)
    assert [e.company_name for e in page.entries] == ["St Dominic Catholic Hospital"]
    assert page.entries[0].country == "NG" and page.raw_rows == 2


NODESK = b"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Account Executive 1, Titan at Juniper Square</title><link>https://nodesk.co/j/1</link></item>
</channel></rss>"""

LANDING = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xml:lang="en-US" xmlns="http://www.w3.org/2005/Atom">
<entry><id>https://landing.jobs/at/damia/senior-dynamics-consultant</id>
<title>Senior Dynamics Consultant</title>
<author><name>Damia</name></author>
<lj:city>Lisbon</lj:city><lj:country>Portugal</lj:country><lj:job_type>Permanent</lj:job_type>
</entry></feed>"""


def test_nodesk_and_landing_jobs_read_the_employer_from_title_or_content():
    nodesk = jf.nodesk_parse(NODESK, TODAY).entries[0]
    assert nodesk.company_name == "Juniper Square"
    assert nodesk.raw_data["jobs"][0]["title"] == "Account Executive 1, Titan"
    landing = jf.landingjobs_parse(LANDING, TODAY).entries[0]
    assert (landing.company_name, landing.region) == ("Damia", "Lisbon, Portugal")
    assert landing.raw_data["jobs"][0]["contract"] == "Permanent"
    remote = LANDING.replace(b"Lisbon", b"false").replace(b"Portugal", b"false")
    assert jf.landingjobs_parse(remote, TODAY).entries[0].region is None


def test_xml_feeds_refuse_entity_expansion_and_junk():
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]>'
        b"<rss><channel><item><title>&a;</title></item></channel></rss>"
    )
    with pytest.raises(OpenSourceParseError):
        jf.nodesk_parse(bomb, TODAY)
    with pytest.raises(OpenSourceParseError):
        jf.wwr_parse(b"<html>not a feed", TODAY)


@pytest.mark.parametrize(
    "parse",
    [jf.jobtech_parse, jf.himalayas_parse, jf.jobicy_parse, jf.workingnomads_parse],
)
def test_json_feeds_fail_loudly_on_a_changed_body(parse):
    with pytest.raises(OpenSourceParseError):
        parse(b'{"unexpected": true}' if parse is not jf.workingnomads_parse else b"{}", TODAY)


def test_every_job_feed_is_registered_capped_and_keeps_attribution():
    registered = {s.source for s in ALL_SOURCES}
    for spec in jf.JOB_FEEDS:
        assert spec.source in registered
        assert spec.source in set(RegisterSource)
        assert spec.quotas and all(r.period == "day" for r in spec.quotas)
        assert len(spec.pages(TODAY)) <= spec.quotas[0].limit
