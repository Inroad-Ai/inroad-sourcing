"""Seeding a new industry: search results and Wikidata rows become leads by
rules alone."""

from __future__ import annotations

from app.domain.olostep import SearchHit
from app.pipelines.industry_explore.core.industry_list import Industry, SubIndustry, hint_matches
from app.pipelines.industry_explore.steps.seed import rules

TEXTILES = Industry(
    slug="textiles-and-apparel",
    name="Textiles and apparel",
    blurb="Mills, weaving and clothing makers.",
    sub_industries=(
        SubIndustry("weaving", "Weaving mills"),
        SubIndustry("clothing", "Clothing manufacturing"),
    ),
    hint_words=("textiles and apparel", "textile", "apparel"),
    open=True,
    custom=True,
)


def test_searches_start_with_the_industry_then_its_parts():
    assert rules.search_queries(TEXTILES, limit=2) == [
        "Textiles and apparel company official website",
        "Weaving mills company official website",
    ]


def test_only_a_companys_own_page_becomes_a_lead():
    hits = [
        SearchHit("https://www.arvind.com/", "Arvind Limited | Textiles", "Denim maker"),
        SearchHit("https://en.wikipedia.org/wiki/Textile", "Textile - Wikipedia"),
        SearchHit("https://blog.example.org/a/b/c/d", "Our story"),
        SearchHit("https://www.fibre2fashion.com/", "Top 10 textile companies in 2026"),
        SearchHit("https://www.arvind.com/about", "About us"),  # same company again
        SearchHit("https://ministry.gov.uk/", "Textile policy"),
        SearchHit("https://www.tciexpress.in", "Best Textile Company | Top Textile Company"),
        SearchHit("https://maker.example.com/news/item", "Maker opens a mill"),
        SearchHit("https://rocketreach.co/x", "Arvind profile"),
    ]
    leads = rules.leads_from_hits(TEXTILES, [("q", hits)])
    assert [(lead.domain, lead.company_name) for lead in leads] == [
        ("arvind.com", "Arvind Limited"),
        ("tciexpress.in", "Tciexpress"),
    ]
    lead = leads[0]
    assert lead.source == "olostep_industry"
    assert lead.external_id == "textiles-and-apparel:arvind.com"
    assert lead.raw_data["description"] == "Denim maker"
    # The collect step finds it by the industry's own hint words.
    assert hint_matches(TEXTILES, lead.industry_hint or "")


def test_wikidata_words_skip_the_broad_ones():
    assert rules.industry_words(TEXTILES) == ["textile", "apparel", "weaving", "mill", "clothing"]
    assert 'REGEX(?il, "\\\\b(textile|apparel)"' in rules.wikidata_query(
        ["textile", "apparel"], limit=10
    )


def test_wikidata_rows_become_leads_with_a_website():
    body = (
        b"item,name,website,industry,country\n"
        b"http://www.wikidata.org/entity/Q1,Raymond Group,https://www.raymond.in/,"
        b"textile industry,IN\n"
        b"http://www.wikidata.org/entity/Q2,No Site Ltd,,textile industry,GB\n"
        b"http://www.wikidata.org/entity/Q3,Wiki,https://en.wikipedia.org/x,textile,US\n"
    )
    leads = rules.leads_from_wikidata(TEXTILES, body)
    assert [(lead.domain, lead.external_id, lead.country) for lead in leads] == [
        ("raymond.in", "textiles-and-apparel:Q1", "IN")
    ]
    assert leads[0].industry_hint == "Textiles and apparel; textile industry"
