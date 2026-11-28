"""SEC EDGAR full-text search for Form D filings (US private fundraises).
Pure: builds the URL and parses the JSON body; nothing is fetched here."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlencode

EDGAR_HOST = "efts.sec.gov"
SEARCH_URL = f"https://{EDGAR_HOST}/LATEST/search-index"

TECH_QUERIES = (
    "software",
    "artificial intelligence",
    "SaaS",
    "machine learning",
    "fintech",
    "developer tools",
)

_CIK_SUFFIX = re.compile(r"\s*\(CIK\s*\d+\)\s*$")


class EdgarParseError(Exception):
    pass


@dataclass(frozen=True)
class EdgarFiling:
    file_number: str
    company_name: str
    state: str | None
    filed_date: str | None
    form_type: str
    accession: str | None = None


def build_search_url(query: str, start_date: date, end_date: date) -> str:
    params = {
        "q": f'"{query}"',
        "forms": "D",
        "dateRange": "custom",
        "startdt": start_date.isoformat(),
        "enddt": end_date.isoformat(),
    }
    return f"{SEARCH_URL}?{urlencode(params)}"


def parse_search_results(body: bytes) -> list[EdgarFiling]:
    try:
        data = json.loads(body)
        hits = data["hits"]["hits"]
    except (ValueError, KeyError, TypeError) as exc:
        raise EdgarParseError("unexpected EDGAR search body") from exc
    if not isinstance(hits, list):
        raise EdgarParseError("unexpected EDGAR search body")
    out: list[EdgarFiling] = []
    for hit in hits:
        src = hit.get("_source") if isinstance(hit, dict) else None
        if not isinstance(src, dict):
            continue
        names = src.get("display_names") or []
        numbers = src.get("file_num") or []
        if not names or not numbers:
            continue
        name = _CIK_SUFFIX.sub("", str(names[0])).strip()
        if not name:
            continue
        states = src.get("biz_states") or src.get("inc_states") or []
        out.append(
            EdgarFiling(
                file_number=str(numbers[0]),
                company_name=name,
                state=str(states[0]) if states else None,
                filed_date=src.get("file_date"),
                form_type=str(src.get("form") or "D"),
                accession=src.get("adsh"),
            )
        )
    return out
