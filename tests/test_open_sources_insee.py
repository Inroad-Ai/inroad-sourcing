"""INSEE SIRENE (keyed France source) and keyed-cron handling. No network."""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.core.settings import settings
from app.discovery.open_sources import insee_sirene
from app.domain.open_sources import OpenSourceParseError
from app.jobs import open_source_intakes
from app.services import open_source_intake

TODAY = date(2026, 12, 10)


def _unit(siren, name, *, category="5710", code="62.01Z"):
    return {
        "siren": siren,
        "dateCreationUniteLegale": "2026-12-01",
        "periodesUniteLegale": [
            {
                "denominationUniteLegale": name,
                "categorieJuridiqueUniteLegale": category,
                "activitePrincipaleUniteLegale": code,
            }
        ],
    }


def test_query_covers_the_window_codes_and_active_public_units():
    query = insee_sirene.insee_query(TODAY)
    assert "dateCreationUniteLegale:[2026-11-26 TO 2026-12-10]" in query
    assert "statutDiffusionUniteLegale:O" in query
    assert all(f"activitePrincipaleUniteLegale:{c}" in query for c in insee_sirene.INSEE_NAF_CODES)
    assert "etatAdministratifUniteLegale:A" in query


def test_pages_use_offset_paging_and_never_carry_the_key():
    pages = insee_sirene.insee_pages(TODAY)
    assert [p.url.count("debut=") for p in pages] == [1, 1]
    assert "debut=1000" in pages[1].url
    assert all("Api-Key" not in p.url for p in pages)


def test_parse_drops_sole_traders_and_hidden_names():
    body = json.dumps(
        {
            "header": {"statut": 200, "total": 3},
            "unitesLegales": [
                _unit("103885729", "SASU MARCHAND"),
                _unit("102443637", "URCA", category="1000"),
                _unit("100000000", "[ND]"),
            ],
        }
    ).encode()
    parsed = insee_sirene.insee_parse(body, TODAY)
    assert parsed.raw_rows == 3
    assert [
        (e.external_id, e.company_name, e.country, e.industry_hint) for e in parsed.entries
    ] == [("103885729", "SASU MARCHAND", "FR", "62.01Z")]


def test_parse_treats_404_as_no_results_and_rejects_garbage():
    no_match = json.dumps({"header": {"statut": 404, "message": "Aucun élément trouvé"}})
    assert insee_sirene.insee_parse(no_match.encode(), TODAY).entries == []
    with pytest.raises(OpenSourceParseError):
        insee_sirene.insee_parse(b"<html/>", TODAY)


@pytest.mark.asyncio
async def test_a_keyed_job_without_its_key_does_not_run(monkeypatch):
    schedule = next(s for s in open_source_intakes.SCHEDULES if s.headers is not None)
    called = False

    async def fake_run(*args, **kwargs):  # pragma: no cover - must not be reached
        nonlocal called
        called = True

    monkeypatch.setattr(open_source_intake, "run", fake_run)
    monkeypatch.setattr(settings, schedule.flag, True)
    monkeypatch.setattr(settings, "insee_sirene_api_key", type(settings.insee_sirene_api_key)(""))
    await open_source_intakes.make_job(schedule)({})
    assert called is False


def test_the_key_header_is_built_from_settings_only_when_set(monkeypatch):
    schedule = next(s for s in open_source_intakes.SCHEDULES if s.headers is not None)
    secret = type(settings.insee_sirene_api_key)
    monkeypatch.setattr(settings, "insee_sirene_api_key", secret("abc"))
    assert schedule.headers() == {insee_sirene.KEY_HEADER: "abc"}
    monkeypatch.setattr(settings, "insee_sirene_api_key", secret(""))
    assert schedule.headers() == {}
