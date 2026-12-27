"""Mapping the merged company CSV to register leads. No database, no network."""

from __future__ import annotations

import pytest

from app.discovery.company_dataset import RowSkipped, main_site, map_row


def _row(**over: str) -> dict[str, str]:
    return {
        "company_name": " Acme ",
        "domain": "acme.com",
        "country": "US",
        "region": "",
        "industry_hint": "software",
        "sources": "yc|wikidata_world",
        "source_count": "2",
        "has_website": "yes",
        "generic_registry_only": "no",
        "raw_data_json": '{"batch": "S13"}',
        **over,
    }


def test_maps_every_field():
    entry = map_row(_row())
    assert (entry.source, entry.external_id, entry.domain) == (
        "company_dataset",
        "acme.com",
        "acme.com",
    )
    assert (entry.company_name, entry.country) == ("Acme", "US")
    assert (entry.region, entry.industry_hint) == (None, "software")
    assert entry.raw_data == {
        "batch": "S13",
        "dataset_sources": ["yc", "wikidata_world"],
        "generic_registry_only": False,
    }


@pytest.mark.parametrize(
    ("raw", "expected"), [("UK", "GB"), ("gb", "GB"), ("", ""), ("England", "")]
)
def test_country(raw: str, expected: str):
    assert map_row(_row(country=raw)).country == expected


def test_international_domain_is_stored_as_ascii():
    assert map_row(_row(domain="rüedu.ch")).domain == "xn--redu-0ra.ch"


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"company_name": " "}, "no_name"),
        ({"domain": ""}, "no_domain"),
        ({"domain": "112.126.90.210"}, "bad_domain"),
        ({"domain": "regio.ee,"}, "bad_domain"),
        ({"domain": "linkedin.com"}, "bad_domain"),
        ({"domain": "city.kobe.jp"}, "public_body"),
        ({"domain": "defra.gov.uk"}, "public_body"),
        ({"domain": "mit.edu"}, "public_body"),
        ({"domain": "acme.teamtailor.com"}, "platform_page"),
        ({"raw_data_json": "{"}, "bad_json"),
        ({"raw_data_json": "[]"}, "bad_json"),
    ],
)
def test_unusable_rows_are_skipped(over: dict[str, str], reason: str):
    with pytest.raises(RowSkipped, match=reason):
        map_row(_row(**over))


def test_nul_characters_are_removed():
    entry = map_row(_row(company_name="Ac\x00me", raw_data_json='{"a": "x\\u0000y"}'))
    assert entry.company_name == "Acme"
    assert entry.raw_data["a"] == "xy"


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        ("about.att.com", "att.com"),
        ("corp.mobile.rakuten.co.jp", "mobile.rakuten.co.jp"),
        ("mobility.siemens.com", "mobility.siemens.com"),
        ("shop.pages.dev", "shop.pages.dev"),
        ("shop.com", "shop.com"),
        ("jobs.co.uk", "jobs.co.uk"),
    ],
)
def test_main_site(domain: str, expected: str):
    assert main_site(domain) == expected


def test_a_cut_domain_keeps_the_listed_one():
    entry = map_row(_row(domain="about.att.com"))
    assert (entry.domain, entry.raw_data["listed_domain"]) == ("att.com", "about.att.com")
