"""EIC Accelerator (via CORDIS) and the open ATS board list. Pure: every body
is a small inline sample shaped like the live file (checked Dec 2026)."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from urllib.parse import urlsplit

import pytest

from app.discovery.open_sources import signals_misc
from app.domain.open_sources import OpenSourceParseError

TODAY = date(2026, 12, 10)

_PROJECT_HEADER = (
    "id;acronym;status;title;fundingScheme;masterCall;ecSignatureDate;startDate;objective"
)
_ORG_HEADER = (
    "projectID;projectAcronym;organisationID;vatNumber;name;SME;activityType;"
    "city;country;organizationURL;role;ecContribution"
)


def _cordis_zip(projects: list[str], orgs: list[str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("project.csv", "\n".join([_PROJECT_HEADER, *projects]))
        archive.writestr("organization.csv", "\n".join([_ORG_HEADER, *orgs]))
    return buffer.getvalue()


# ------------------------------------------------------------------ EIC Accelerator


def test_eic_keeps_coordinators_of_accelerator_grants_only():
    body = _cordis_zip(
        projects=[
            "190101940;HyperCollar4D;SIGNED;T;HORIZON-EIC-ACC-BF;HORIZON-EIC-2021-ACC;"
            '2022-06-17;2022-01-01;"has; a semicolon"',
            "190102649;RePace;CLOSED;T;HORIZON-EIC-ACC;HORIZON-EIC-2021-ACC;2022-05-01;2022-03-01;x",
            "101000001;PATHFIND;SIGNED;T;HORIZON-EIC;HORIZON-EIC-2021-PATHFINDER;2022-01-01;;x",
        ],
        orgs=[
            "190101940;HyperCollar4D;925294641;NL855065023B01;SENSIUS BV;true;PRC;Rotterdam;NL;"
            "https://www.sensius.eu;coordinator;2500000",
            "190101940;HyperCollar4D;999;;Affiliate BV;true;PRC;Delft;NL;;thirdParty;0",
            "190102649;RePace;909183620;FI28180584;ASKEL HEALTHCARE OY;true;PRC;Helsinki;FI;;"
            "coordinator;2499000",
            "101000001;PATHFIND;111;;Pathfinder Uni;false;HES;Paris;FR;;coordinator;3000000",
        ],
    )
    parsed = signals_misc.eic_parse(body, TODAY)
    assert parsed.raw_rows == 2
    by_id = {e.external_id: e for e in parsed.entries}
    assert set(by_id) == {"925294641", "909183620"}
    sensius = by_id["925294641"]
    assert sensius.source == "eic_accelerator"
    assert (sensius.company_name, sensius.country, sensius.region, sensius.domain) == (
        "SENSIUS BV",
        "NL",
        "Rotterdam",
        "sensius.eu",
    )
    grant = sensius.raw_data["grants"][0]
    assert grant["blended_finance"] is True and grant["eu_grant_eur"] == 2500000.0
    assert by_id["909183620"].domain is None
    assert by_id["909183620"].raw_data["grants"][0]["blended_finance"] is False


def test_eic_merges_two_grants_of_one_company():
    body = _cordis_zip(
        projects=[
            "1;A;SIGNED;T;HORIZON-EIC-ACC;C1;2023-01-01;2023-01-01;x",
            "2;B;SIGNED;T;HORIZON-EIC-ACC-BF;C2;2025-01-01;2025-01-01;x",
        ],
        orgs=[
            "1;A;77;;Acme Robotics SAS;true;PRC;Paris;FR;;coordinator;1000000",
            "2;B;77;;Acme Robotics SAS;true;PRC;Paris;FR;;coordinator;2000000",
        ],
    )
    parsed = signals_misc.eic_parse(body, TODAY)
    assert len(parsed.entries) == 1
    assert [g["acronym"] for g in parsed.entries[0].raw_data["grants"]] == ["A", "B"]


def test_eic_rejects_a_body_that_is_not_the_cordis_zip():
    with pytest.raises(OpenSourceParseError):
        signals_misc.eic_parse(b"<html>maintenance</html>", TODAY)


def test_eic_rejects_changed_columns():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("project.csv", "projectId;scheme\n1;HORIZON-EIC-ACC")
        archive.writestr("organization.csv", _ORG_HEADER)
    with pytest.raises(OpenSourceParseError):
        signals_misc.eic_parse(buffer.getvalue(), TODAY)


def test_eic_requests_one_cordis_file_on_its_host():
    pages = signals_misc.eic_pages(TODAY)
    assert len(pages) == 1
    assert urlsplit(pages[0].url).hostname == signals_misc.EIC_ACCELERATOR.host


# ------------------------------------------------------------------ ATS board list


def test_ats_list_turns_boards_into_leads():
    body = (
        "﻿name,slug,url\n"
        "*SCAPE SG,scapesg,https://job-boards.greenhouse.io/scapesg\n"
        ",acme-robotics,https://jobs.lever.co/acme-robotics\n"
        "0g Labs,0g,https://jobs.ashbyhq.com/0g\n"
        "Dup,0G,https://jobs.ashbyhq.com/0G\n"
        "Elsewhere,x,https://careers.example.com/x\n"
        "Bad token,../etc,https://jobs.lever.co/whatever\n"
    ).encode()
    parsed = signals_misc.ats_parse(body, TODAY)
    assert parsed.raw_rows == 6
    by_id = {e.external_id: e for e in parsed.entries}
    assert set(by_id) == {"greenhouse:scapesg", "lever:acme-robotics", "ashby:0g"}
    lever = by_id["lever:acme-robotics"]
    assert lever.source == "ats_board_list"
    assert lever.company_name == "Acme Robotics"  # from the token when no name is given
    assert lever.domain is None  # a board is not the company's site
    assert lever.raw_data == {
        "ats": "lever",
        "board_token": "acme-robotics",
        "board_url": "https://jobs.lever.co/acme-robotics",
    }
    assert by_id["greenhouse:scapesg"].raw_data["board_url"] == (
        "https://job-boards.greenhouse.io/scapesg"
    )


def test_ats_list_takes_the_token_from_the_url_when_slug_is_missing():
    body = b"name,url\nLegacy Co,https://boards.greenhouse.io/legacyco/jobs/1\nOld,justaslug\n"
    parsed = signals_misc.ats_parse(body, TODAY)
    assert [e.external_id for e in parsed.entries] == ["greenhouse:legacyco"]


def test_ats_list_rejects_unexpected_columns():
    with pytest.raises(OpenSourceParseError):
        signals_misc.ats_parse(b"company,board\nAcme,acme\n", TODAY)


def test_ats_list_requests_one_file_per_provider_on_its_host():
    pages = signals_misc.ats_pages(TODAY)
    assert [p.url.rsplit("/", 1)[-1] for p in pages] == [
        "greenhouse.csv",
        "lever.csv",
        "ashby.csv",
    ]
    assert {urlsplit(p.url).hostname for p in pages} == {signals_misc.ATS_BOARD_LIST.host}
    assert all(p.page_size is None for p in pages)
