"""The UK Home Office register of licensed sponsors (workers), published on
gov.uk as a CSV under the Open Government Licence v3.0 and updated most
weekdays. Pure: finding the CSV on the publication page, parsing it, and
the name keys a company is looked up by. The register lists organisation
names only, never domains, so a match is a label ("licensed to sponsor in
the UK"), never proof of anything else."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date

PUBLICATION_URL = "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers"
PUBLICATION_HOST = "www.gov.uk"
ASSET_HOST = "assets.publishing.service.gov.uk"
ATTRIBUTION = "Contains public sector information licensed under the Open Government Licence v3.0."

_CSV_LINK = re.compile(r"https://assets\.publishing\.service\.gov\.uk/[^\"'\s<>]+?\.csv")
_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})\.csv$")
_TRADING_AS = re.compile(r"\s+(?:t/a|t\.a\.|trading as)\s+", re.I)
_SUFFIXES = frozenset(
    {"ltd", "limited", "plc", "llp", "llc", "inc", "incorporated", "corp", "corporation",
     "co", "company", "group", "holdings", "uk", "the", "gmbh", "bv", "sa", "ag"}
)  # fmt: skip
# Words a registered name carries that the brand a posting shows often does
# not ("Monzo Bank Limited" is Monzo): a second, core key drops them.
_DESCRIPTORS = frozenset(
    {"bank", "technologies", "technology", "tech", "software", "labs", "systems", "digital",
     "solutions", "services", "international", "global", "europe", "ventures", "studios"}
)  # fmt: skip
_WORD = re.compile(r"[a-z0-9]+")
MAX_FIELD = 300


@dataclass(frozen=True)
class SponsorRow:
    organisation_name: str
    name_keys: tuple[str, ...]
    town: str | None
    county: str | None
    type_rating: str | None
    route: str | None


def find_csv(publication_html: str) -> tuple[str, date | None] | None:
    """The register's CSV link and the date in its file name."""
    match = _CSV_LINK.search(publication_html)
    if not match:
        return None
    url = match.group(0)
    dated = _DATE.search(url)
    return url, date.fromisoformat(dated.group(1)) if dated else None


def parse(csv_text: str) -> list[SponsorRow]:
    rows = []
    for record in csv.DictReader(io.StringIO(csv_text)):
        name = _clean(record.get("Organisation Name"))
        if not name:
            continue
        keys = name_keys(name)
        if not keys:
            continue
        rows.append(
            SponsorRow(
                organisation_name=name,
                name_keys=keys,
                town=_clean(record.get("Town/City")),
                county=_clean(record.get("County")),
                type_rating=_clean(record.get("Type & Rating")),
                route=_clean(record.get("Route")),
            )
        )
    return rows


def name_keys(name: str) -> tuple[str, ...]:
    """Lower-case words without legal suffixes, joined: "Acme Robotics Ltd"
    and "ACME ROBOTICS LIMITED" share "acmerobotics"; the core key also
    drops descriptor words. A trading-as name gives keys of its own."""
    keys: list[str] = []
    for part in _TRADING_AS.split(name):
        words = [w for w in _WORD.findall(part.lower()) if w not in _SUFFIXES]
        core = [w for w in words if w not in _DESCRIPTORS]
        for key in ("".join(words), "".join(core)):
            if len(key) >= 3 and key not in keys:
                keys.append(key)
    return tuple(keys)


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    text = " ".join(value.split())
    return text[:MAX_FIELD] or None
