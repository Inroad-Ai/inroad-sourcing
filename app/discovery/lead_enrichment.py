"""Pure parsers for the lead-enrichment crons: YC company pages (founders),
HN hiring posts (company hiring inboxes). Nothing here fetches."""

from __future__ import annotations

import html
import json
import re
from urllib.parse import parse_qs, urlsplit


class EnrichmentParseError(Exception):
    pass


# ---------------------------------------------------------------- YC company page
YC_HOST = "www.ycombinator.com"
_DATA_PAGE = re.compile(r'data-page="([^"]+)"')


def yc_company_url(slug: str) -> str:
    return f"https://{YC_HOST}/companies/{slug}"


def parse_yc_company(page: str) -> dict:
    """Founders (name and title only), year founded and the company's own
    LinkedIn page, from the JSON YC embeds in the page."""
    match = _DATA_PAGE.search(page)
    try:
        company = json.loads(html.unescape(match.group(1)))["props"]["company"] if match else None
    except (ValueError, KeyError, TypeError) as exc:
        raise EnrichmentParseError("unexpected YC company page") from exc
    if not isinstance(company, dict):
        raise EnrichmentParseError("unexpected YC company page")
    founders = [
        {"name": str(f.get("full_name")).strip(), "role": (f.get("title") or "founder").strip()}
        for f in company.get("founders") or []
        if isinstance(f, dict) and f.get("full_name")
    ]
    return {
        "founders": founders[:10],
        "founded_year": company.get("year_founded"),
        "company_linkedin": company.get("linkedin_url") or None,
    }


# ---------------------------------------------------------------- HN hiring inbox
HN_API_HOST = "hacker-news.firebaseio.com"
# Company inboxes, not people: these are what a job seeker should write to,
# and none of them is personal data.
ROLE_INBOXES = frozenset(
    {
        "jobs",
        "job",
        "careers",
        "career",
        "hiring",
        "recruiting",
        "recruitment",
        "recruit",
        "talent",
        "hr",
        "people",
        "work",
        "join",
        "joinus",
        "apply",
        "team",
        "hello",
        "contact",
    }
)
_EMAIL = re.compile(r"\b([a-z0-9._%+-]+)@([a-z0-9-]+(?:\.[a-z0-9-]+)+)\b", re.I)
_OBFUSCATED = re.compile(
    r"\b([a-z0-9._%+-]+)\s*[\[(]\s*at\s*[\])]\s*"
    r"([a-z0-9-]+(?:(?:\.|\s*[\[(]\s*dot\s*[\])]\s*)[a-z0-9-]+)+)",
    re.I,
)


def hn_item_id(post_url: str) -> int | None:
    values = parse_qs(urlsplit(post_url).query).get("id") or []
    return int(values[0]) if values and values[0].isdigit() else None


def hn_item_url(item_id: int) -> str:
    return f"https://{HN_API_HOST}/v0/item/{item_id}.json"


def hiring_inboxes(item_body: bytes, domain: str) -> list[str]:
    """Role addresses on the resolved company domain (or its subdomains) in
    the post text, including 'jobs [at] acme [dot] com'. Named personal
    addresses are never returned."""
    try:
        item = json.loads(item_body)
    except ValueError as exc:
        raise EnrichmentParseError("unexpected HN item") from exc
    if not isinstance(item, dict) or item.get("deleted") or item.get("dead"):
        return []
    body = html.unescape(re.sub(r"<[^>]+>", " ", str(item.get("text") or "")))
    found: list[str] = []
    candidates = list(_EMAIL.findall(body)) + [
        (local, re.sub(r"\s*[\[(]\s*dot\s*[\])]\s*", ".", host))
        for local, host in _OBFUSCATED.findall(body)
    ]
    for local, host in candidates:
        local, host = local.lower().strip("."), host.lower().strip(".")
        if local in ROLE_INBOXES and (host == domain or host.endswith("." + domain)):
            address = f"{local}@{host}"
            if address not in found:
                found.append(address)
    return found
