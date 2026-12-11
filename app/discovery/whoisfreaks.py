"""WhoisFreaks live WHOIS (api.whoisfreaks.com), used only for a domain's
age: the noise filter's "at least two years of history" check. Pure: builds
the URLs and parses the bodies; nothing is fetched here.

WHOIS answers carry registrant and admin contacts (personal data): only the
creation/expiry dates and the registrar name are ever read. The key travels
as the `apiKey` query parameter (WhoisFreaks takes no header), so these URLs
must never be logged."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlencode

WHOISFREAKS_HOST = "api.whoisfreaks.com"
WHOIS_URL = f"https://{WHOISFREAKS_HOST}/v1.0/whois"
USAGE_URL = f"https://{WHOISFREAKS_HOST}/v1.0/whoisapi/usage"


class WhoisParseError(Exception):
    pass


@dataclass(frozen=True)
class DomainAge:
    domain: str
    created_on: date | None
    expires_on: date | None
    registrar: str | None


def whois_url(domain: str, api_key: str) -> str:
    return f"{WHOIS_URL}?" + urlencode({"apiKey": api_key, "whois": "live", "domainName": domain})


def usage_url(api_key: str) -> str:
    return f"{USAGE_URL}?" + urlencode({"apiKey": api_key})


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def parse_whois(body: bytes, domain: str) -> DomainAge:
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise WhoisParseError("unexpected WhoisFreaks body") from exc
    if not isinstance(data, dict) or "status" not in data:
        raise WhoisParseError("unexpected WhoisFreaks body")
    registrar = data.get("domain_registrar")
    return DomainAge(
        domain=domain,
        created_on=_day(data.get("create_date")),
        expires_on=_day(data.get("expiry_date")),
        registrar=(registrar.get("registrar_name") if isinstance(registrar, dict) else None)
        or None,
    )


def parse_remaining_credits(body: bytes) -> int:
    try:
        credits = json.loads(body)["apiCredits"]
        return max(0, int(credits["totalCredits"]) - int(credits["servedRequest"]))
    except (ValueError, KeyError, TypeError) as exc:
        raise WhoisParseError("unexpected WhoisFreaks usage body") from exc
