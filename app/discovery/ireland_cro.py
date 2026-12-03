"""Ireland CRO open data (opendata.cro.ie, a CKAN portal). The company
records are public and need no key; the older services.cro.ie API does.
Pure: builds the URL and parses the JSON body."""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlencode

CRO_HOST = "opendata.cro.ie"
COMPANIES_RESOURCE_ID = "3fef41bc-b8f4-4b10-8434-ce51c29b1bba"
SEARCH_URL = f"https://{CRO_HOST}/api/3/action/datastore_search"
ACTIVE_STATUS = "normal"

TECH_QUERIES = ("software", "technology", "digital", "data", "cyber", "robotics", "AI")


class CroParseError(Exception):
    pass


@dataclass(frozen=True)
class CroCompany:
    company_number: str
    company_name: str
    type: str | None
    status: str | None
    address: str | None


def build_search_url(query: str, limit: int, offset: int = 0) -> str:
    params = {
        "resource_id": COMPANIES_RESOURCE_ID,
        "q": query,
        "limit": limit,
        "offset": offset,
    }
    return f"{SEARCH_URL}?{urlencode(params)}"


def is_active(company: CroCompany) -> bool:
    return (company.status or "").strip().lower() == ACTIVE_STATUS


def parse_company_list(body: bytes) -> list[CroCompany]:
    try:
        records = json.loads(body)["result"]["records"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CroParseError("unexpected CRO body") from exc
    if not isinstance(records, list):
        raise CroParseError("unexpected CRO body")
    out: list[CroCompany] = []
    for rec in records:
        if not isinstance(rec, dict) or rec.get("company_num") is None:
            continue
        name = str(rec.get("company_name") or "").strip()
        if not name:
            continue
        lines = [str(rec.get(f"company_address_{i}") or "").strip() for i in range(1, 5)]
        out.append(
            CroCompany(
                company_number=str(rec["company_num"]),
                company_name=name,
                type=rec.get("company_type"),
                status=rec.get("company_status"),
                address=", ".join(p for p in lines if p) or None,
            )
        )
    return out
