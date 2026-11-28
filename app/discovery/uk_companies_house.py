"""UK Companies House advanced search, by software SIC code. Pure: builds
the URL, the Basic-auth header and parses the JSON body."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlencode

CH_HOST = "api.company-information.service.gov.uk"
SEARCH_URL = f"https://{CH_HOST}/advanced-search/companies"
ACTIVE_STATUS = "active"

# Software and IT: 62011 ready-made interactive leisure software, 62012
# business software, 62020 IT consultancy, 62090 other IT services, 63110
# data processing and hosting, 63120 web portals.
TECH_SIC_CODES = ("62011", "62012", "62020", "62090", "63110", "63120")


class ChParseError(Exception):
    pass


@dataclass(frozen=True)
class ChCompany:
    company_number: str
    company_name: str
    company_status: str | None
    address_snippet: str | None
    sic_codes: tuple[str, ...]


def basic_auth_header(api_key: str) -> dict[str, str]:
    """Companies House takes the key as the Basic-auth user, empty password."""
    token = base64.b64encode(f"{api_key}:".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def build_search_url(
    sic_code: str, size: int, start_index: int = 0, incorporated_from: date | None = None
) -> str:
    params: dict[str, str | int] = {
        "sic_codes": sic_code,
        "company_status": ACTIVE_STATUS,
        "size": size,
        "start_index": start_index,
    }
    if incorporated_from is not None:
        params["incorporated_from"] = incorporated_from.isoformat()
    return f"{SEARCH_URL}?{urlencode(params)}"


def is_active(company: ChCompany) -> bool:
    return (company.company_status or "").strip().lower() == ACTIVE_STATUS


def _address(raw: object) -> str | None:
    if not isinstance(raw, dict):
        return None
    keys = ("address_line_1", "locality", "region", "postal_code")
    parts = [str(raw[k]).strip() for k in keys if raw.get(k)]
    return ", ".join(parts) or None


def parse_search_results(body: bytes) -> list[ChCompany]:
    try:
        items = json.loads(body).get("items", [])
    except (ValueError, AttributeError) as exc:
        raise ChParseError("unexpected Companies House body") from exc
    if not isinstance(items, list):
        raise ChParseError("unexpected Companies House body")
    out: list[ChCompany] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        number = str(item.get("company_number") or "").strip()
        name = str(item.get("company_name") or "").strip()
        if not number or not name:
            continue
        sics = item.get("sic_codes") or []
        out.append(
            ChCompany(
                company_number=number,
                company_name=name,
                company_status=item.get("company_status"),
                address_snippet=_address(item.get("registered_office_address")),
                sic_codes=tuple(str(s) for s in sics) if isinstance(sics, list) else (),
            )
        )
    return out
