"""Maps a row of the merged company CSV (datasets/companies_final.csv) to a
register lead. Pure: no file, network or database access."""

from __future__ import annotations

import json
import re
from typing import Any

import tldextract

from app.discovery.scope_policy import registrable_domain
from app.domain.register_discovery import RegisterEntry, RegisterSource, company_host
from app.signals.identity_match import PLATFORM_DOMAINS
from app.utils.domain import research_target

COLUMNS = frozenset(
    {
        "company_name",
        "domain",
        "country",
        "region",
        "industry_hint",
        "sources",
        "generic_registry_only",
        "raw_data_json",
    }
)

_COUNTRY = re.compile(r"^[A-Z]{2}$")
_COUNTRY_ALIASES = {"UK": "GB", "EL": "GR"}  # EU codes that differ from ISO 3166

# Subdomains that are a section, country or language of one company's site:
# 'about.att.com' is AT&T's att.com. Any other subdomain may be a business of
# its own ('mobility.siemens.com') and is kept.
_SITE_SECTIONS = frozenset(
    [
        "about",
        "app",
        "blog",
        "career",
        "careers",
        "company",
        "corp",
        "corporate",
        "de",
        "en",
        "eng",
        "english",
        "es",
        "eu",
        "fr",
        "global",
        "group",
        "home",
        "info",
        "international",
        "investor",
        "investors",
        "ir",
        "it",
        "jobb",
        "jobs",
        "jp",
        "karriar",
        "m",
        "new",
        "news",
        "press",
        "shop",
        "store",
        "uk",
        "us",
        "usa",
        "web",
        "www",
        "www1",
        "www2",
        "www3",
        "wwww",
    ]
)
# Labels of a public suffix that only public bodies and schools register under.
_PUBLIC_BODY_LABELS = frozenset(
    ["ac", "edu", "gob", "gouv", "gov", "govt", "k12", "mil", "nhs", "sch", "school"]
)
_TOWN_LABELS = frozenset(
    ["ci", "city", "metro", "pref", "town", "vill"]
)  # 'city.kobe.jp', 'ci.x.ca.us'

# Counts hosts like 'wixsite.com' and 'pages.dev' as suffixes, so a hosted
# site is never cut down to its host. Bundled list only: no network.
_hosted = tldextract.TLDExtract(
    suffix_list_urls=(), cache_dir=None, include_psl_private_domains=True
)


class RowSkipped(Exception):
    """The row can't become a lead; the message is the reason."""


def _text(value: str | None) -> str:
    # Postgres text and jsonb refuse NUL.
    return (value or "").replace("\x00", "").strip()


def _country(value: str | None) -> str:
    code = _text(value).upper()
    code = _COUNTRY_ALIASES.get(code, code)
    return code if _COUNTRY.match(code) else ""


def _domain(value: str) -> str | None:
    try:
        ascii_host = value.encode("idna").decode("ascii")  # 'rüedu.ch' -> 'xn--...'
    except UnicodeError:
        return None
    domain = research_target(ascii_host)
    return company_host(f"https://{domain}") if domain else None


def _is_public_body(domain: str) -> bool:
    suffix = _hosted(domain).suffix.split(".")
    # A bare '.ac' is open to anyone; 'ac.uk' is not.
    if suffix[-1] in {"edu", "gov", "mil"} or _PUBLIC_BODY_LABELS & set(suffix[:-1]):
        return True
    labels = domain.split(".")
    return labels[-1] in {"jp", "us"} and len(labels) > 2 and labels[0] in _TOWN_LABELS


def main_site(domain: str) -> str:
    """The domain without leading site-section labels."""
    hosted = _hosted(domain)
    root = f"{hosted.domain}.{hosted.suffix}"
    while domain != root and domain.endswith("." + root):
        label, rest = domain.split(".", 1)
        if label not in _SITE_SECTIONS:
            break
        domain = rest
    return domain


def company_site(value: str) -> str:
    """The company domain for a CSV `domain` value. Raises RowSkipped."""
    listed = _domain(value)
    if listed is None:
        raise RowSkipped("bad_domain")
    if _is_public_body(listed):
        raise RowSkipped("public_body")
    root = registrable_domain(listed)
    if listed != root and root in PLATFORM_DOMAINS:
        raise RowSkipped("platform_page")
    return main_site(listed)


def _raw_data(value: str | None) -> dict[str, Any]:
    try:
        data = json.loads((value or "{}").replace("\\u0000", ""))
    except ValueError:
        raise RowSkipped("bad_json") from None
    if not isinstance(data, dict):
        raise RowSkipped("bad_json")
    return data


def map_row(row: dict[str, str]) -> RegisterEntry:
    """The lead for one CSV row. Raises RowSkipped when it has no usable one.

    All rows share one `source`, with the domain as `external_id`: the CSV
    merges several sources into a row and most carry no register id. The
    original sources are kept in raw_data."""
    name = _text(row["company_name"])
    if not name:
        raise RowSkipped("no_name")
    raw_domain = _text(row["domain"])
    if not raw_domain:
        raise RowSkipped("no_domain")
    domain = company_site(raw_domain)
    listed = _domain(raw_domain)
    return RegisterEntry(
        source=RegisterSource.COMPANY_DATASET.value,
        external_id=domain,
        company_name=name,
        country=_country(row["country"]),
        region=_text(row["region"]) or None,
        industry_hint=_text(row["industry_hint"]) or None,
        raw_data={
            **_raw_data(row["raw_data_json"]),
            "dataset_sources": [s for s in _text(row["sources"]).split("|") if s],
            "generic_registry_only": _text(row["generic_registry_only"]) == "yes",
            # The CSV's own value, when it was a section of the company's site.
            **({"listed_domain": listed} if listed != domain else {}),
        },
        domain=domain,
    )
