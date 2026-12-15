"""The bulk-file parsers read a zipped CSV one row at a time, so a big file
never sits in memory as a list of rows. No network."""

from __future__ import annotations

import io
import tracemalloc
import zipfile
from datetime import date

import pytest

from app.discovery.open_sources._common import csv_body, zip_csv
from app.discovery.open_sources.funding import cordis_parse
from app.domain.open_sources import OpenSourceParseError

TODAY = date(2026, 12, 12)
HEADER = (
    "projectID;projectAcronym;organisationID;name;SME;activityType;"
    "country;city;organizationURL;ecContribution;vatNumber\n"
)


def _zip(name: str, content: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, content)
    return out.getvalue()


def test_zip_csv_yields_rows_and_checks_the_header():
    body = _zip("x/organization.csv", "\ufeffa;b\n1;2\n3;4\n")
    with zip_csv(body, "organization.csv", "T", ";", frozenset({"a"})) as rows:
        assert [r["b"] for r in rows] == ["2", "4"]
    with (
        pytest.raises(OpenSourceParseError, match="columns"),
        zip_csv(body, "organization.csv", "T", ";", frozenset({"missing"})),
    ):
        pass
    with (
        pytest.raises(OpenSourceParseError, match="archive"),
        zip_csv(b"not a zip", ".csv", "T", ";"),
    ):
        pass
    with (
        pytest.raises(OpenSourceParseError, match="archive"),
        zip_csv(body, "project.csv", "T", ";"),
    ):
        pass


def test_csv_body_reads_an_unzipped_body():
    with csv_body(b"name,url\nAcme,https://a\n", ",", "T", frozenset({"name"})) as rows:
        assert [r["name"] for r in rows] == ["Acme"]


def test_cordis_parse_memory_does_not_grow_with_the_rows_it_drops():
    # 200k rows, all dropped but one: the parse must not hold them all.
    dropped = "p;P;{i};Big Corp {i};false;PUB;DE;Berlin;;0;\n"
    content = HEADER + "".join(dropped.format(i=i) for i in range(200_000))
    content += "p;P;999;Kept GmbH;true;PRC;DE;Berlin;www.kept.de;1000.5;DE1\n"
    body = _zip("organization.csv", content)
    del content

    tracemalloc.start()
    page = cordis_parse(body, TODAY)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert page.raw_rows == 200_001
    assert [(e.company_name, e.domain) for e in page.entries] == [("Kept GmbH", "kept.de")]
    # The unzipped CSV is ~10 MB and a list of 200k row dicts would be
    # well over 100 MB; streaming stays at a few MB.
    assert peak < 10 * 1024 * 1024
