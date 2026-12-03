"""Manual provider validation - run by a person against real, public boards,
NEVER in CI (no test may depend on a live ATS).

This is the evidence behind app/ats/capabilities.py. Every capability flag
there is False until the behavior it names has been observed here and the
result recorded in the PR. It makes a handful of GET requests to the
provider's public API through the same SafeFetcher the service uses, and
prints the observed facts as JSON.

    uv run python scripts/validate_ats_provider.py greenhouse <board-token>
    uv run python scripts/validate_ats_provider.py lever <site> [--region eu]
    uv run python scripts/validate_ats_provider.py ashby <board-name>
    uv run python scripts/validate_ats_provider.py smartrecruiters <company-id>
    uv run python scripts/validate_ats_provider.py workable <account-slug>
    uv run python scripts/validate_ats_provider.py recruitee <company-subdomain>
    uv run python scripts/validate_ats_provider.py workday <tenant>/<site> --region wd5
    uv run python scripts/validate_ats_provider.py icims <portal-subdomain>

Use a board with more than ~100 postings for the pagination/size checks, and
only boards you are fine probing. What each fact decides is noted inline.

Every board section starts with `listing_state`, which says what actually came
back: `ok`, `empty` (a valid listing with no postings), `fetch_failed` (the
request itself failed, e.g. response_too_large), `http_error` (a non-200
status) or `malformed` (a 200 that is not the expected JSON). Numeric facts are
only printed for `ok` / `empty`; for any other state the run exits with status
2, so a failed fetch can never be read as a board with zero postings."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import secrets
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ats.base import ScanAbort  # noqa: E402
from app.ats.icims import parse_listing  # noqa: E402
from app.ats.registry import default_adapters  # noqa: E402
from app.domain.budget import JobBoardBudget  # noqa: E402
from app.domain.job_board import (  # noqa: E402
    DEFAULT_JOB_BOARD_POLICY,
    GLOBAL_REGION,
    BoardRef,
    JobProvider,
)
from app.net.fetcher import FetchError, SafeFetcher  # noqa: E402

_ICIMS_NEXT = re.compile(r"""<link\b[^>]*\brel\s*=\s*["']next["']""", re.I)
_UUID_TAIL = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


async def probe(adapter, ref: BoardRef, fetcher: SafeFetcher, **url_kwargs) -> dict[str, Any]:
    """One listing request, exactly as the adapter would make it: a GET for
    the JSON providers, Workday's POST query (skip/limit become the body's
    offset/limit), and for iCIMS a GET of the HTML page, parsed into
    {"cards": [...], "has_next": bool} - or None when it is no listing."""
    budget = JobBoardBudget(DEFAULT_JOB_BOARD_POLICY)
    try:
        url = adapter.listing_url(ref, **url_kwargs)
        hosts = adapter.allowed_hosts(ref)
    except ScanAbort as exc:  # a token the adapter refuses: nothing is sent
        return {"url": None, "fetch_error": exc.reason.value}
    json_body = None
    if ref.provider is JobProvider.WORKDAY:
        query = {
            "appliedFacets": {},
            "limit": url_kwargs.get("limit") or 20,
            "offset": url_kwargs.get("skip", 0),
            "searchText": "",
        }
        json_body = json.dumps(query).encode()
    try:
        response = await fetcher.fetch(url, budget=budget, allowed_hosts=hosts, json_body=json_body)
    except FetchError as exc:
        return {"url": url, "fetch_error": exc.reason.value}
    result: dict[str, Any] = {
        "url": url,
        "status": response.status_code,
        "content_type": response.content_type,
        "bytes": response.raw_size_bytes,
    }
    if ref.provider is JobProvider.ICIMS:
        result["payload"] = _icims_payload(response.body, next(iter(hosts)))
        return result
    try:
        result["payload"] = json.loads(response.body)
    except ValueError:
        result["payload"] = None
    return result


def _icims_payload(body: bytes, host: str) -> dict[str, Any] | None:
    page = body.decode("utf-8", errors="replace")
    try:
        cards = parse_listing(page, host)
    except ScanAbort:
        return None
    return {"cards": cards, "has_next": bool(_ICIMS_NEXT.search(page))}


def entries_of(payload: Any) -> list[Any] | None:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        # Greenhouse/Workable use "jobs", SmartRecruiters "content",
        # Recruitee "offers", Workday "jobPostings"; iCIMS is parsed to "cards".
        for key in ("jobs", "content", "offers", "jobPostings", "cards"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return None


USABLE_STATES = ("ok", "empty")


def listing_state(provider: JobProvider, result: dict[str, Any]) -> str:
    """What a probe actually returned - never inferred from an entry count."""
    if "fetch_error" in result:
        return "fetch_failed"
    if result.get("status") != 200:
        return "http_error"
    payload = result.get("payload")
    # Lever answers with a bare array; Greenhouse and Ashby with {"jobs": [...]}.
    shaped = (
        isinstance(payload, list) if provider is JobProvider.LEVER else isinstance(payload, dict)
    )
    entries = entries_of(payload) if shaped else None
    if entries is None:
        return "malformed"
    return "empty" if not entries else "ok"


def unusable(provider: JobProvider, result: dict[str, Any]) -> dict[str, Any] | None:
    """The facts to print instead of numbers when the listing is not usable."""
    state = listing_state(provider, result)
    if state in USABLE_STATES:
        return None
    return {
        "listing_state": state,
        "status": result.get("status"),
        "fetch_error": result.get("fetch_error"),
    }


def summarize(probe_result: dict[str, Any], provider: JobProvider | None = None) -> dict[str, Any]:
    if provider is not None:
        probe_result["listing_state"] = listing_state(provider, probe_result)
    entries = entries_of(probe_result.pop("payload", None))
    probe_result["entries"] = None if entries is None else len(entries)
    return probe_result


async def greenhouse_facts(adapter, ref, fetcher) -> dict[str, Any]:
    result = await probe(adapter, ref, fetcher)
    if (failed := unusable(JobProvider.GREENHOUSE, result)) is not None:
        return failed
    payload = result.get("payload")
    entries = entries_of(payload) or []
    meta = payload.get("meta") if isinstance(payload, dict) else None
    return {
        "listing_state": listing_state(JobProvider.GREENHOUSE, result),
        "entries": len(entries),
        "meta": meta,  # total_field_verified: is meta.total == entries on a >100 job board?
        "meta_total_equals_entries": isinstance(meta, dict) and meta.get("total") == len(entries),
        "first_published_in_list": any("first_published" in e for e in entries),
        "company_name_in_list": any("company_name" in e for e in entries),
        "id_types": sorted({type(e.get("id")).__name__ for e in entries}),
    }


async def lever_facts(adapter, ref, fetcher) -> dict[str, Any]:
    first = await probe(adapter, ref, fetcher, skip=0)
    if (failed := unusable(JobProvider.LEVER, first)) is not None:
        return failed  # nothing else would be meaningful, and it saves requests
    entries = entries_of(first.get("payload")) or []
    return {
        "listing_state": listing_state(JobProvider.LEVER, first),
        "default_page_size_no_limit": len(entries),  # is the list paged by default?
        "created_at_in_list": any("createdAt" in e for e in entries),
        "limit_1000": summarize(
            await probe(adapter, ref, fetcher, skip=0, limit=1000), JobProvider.LEVER
        ),
        "limit_5": summarize(
            await probe(adapter, ref, fetcher, skip=0, limit=5), JobProvider.LEVER
        ),
        # end_of_list_by_empty_page: does paging past the end give [] (not an error)?
        "skip_past_end": summarize(
            await probe(adapter, ref, fetcher, skip=10**6, limit=100), JobProvider.LEVER
        ),
    }


async def ashby_facts(adapter, ref, fetcher) -> dict[str, Any]:
    result = await probe(adapter, ref, fetcher)
    if (failed := unusable(JobProvider.ASHBY, result)) is not None:
        return failed
    entries = entries_of(result.get("payload")) or []
    with_id = [e for e in entries if isinstance(e, dict) and e.get("id")]
    matches = [
        e
        for e in with_id
        if (m := _UUID_TAIL.search(str(e.get("jobUrl", "")))) and m.group(0) == e["id"]
    ]
    return {
        "listing_state": listing_state(JobProvider.ASHBY, result),
        "entries": len(entries),
        "entries_with_id": len(with_id),  # id_fallback_from_url needs id == URL UUID:
        "id_equals_job_url_uuid": len(matches),
        "unlisted_entries": sum(1 for e in entries if e.get("isListed") is False),
    }


async def smartrecruiters_facts(adapter, ref, fetcher) -> dict[str, Any]:
    first = await probe(adapter, ref, fetcher, skip=0, limit=100)
    if (failed := unusable(JobProvider.SMARTRECRUITERS, first)) is not None:
        return failed
    payload = first.get("payload")
    entries = entries_of(payload) or []
    total = payload.get("totalFound") if isinstance(payload, dict) else None
    return {
        "listing_state": listing_state(JobProvider.SMARTRECRUITERS, first),
        "entries": len(entries),
        # total_field_verified: on a >100 job board totalFound should exceed
        # the first page; equality here only proves it for small boards.
        "total_found": total,
        "released_date_in_list": any("releasedDate" in e for e in entries),
        "company_identifier_in_list": all(
            isinstance(e.get("company"), dict) and e["company"].get("identifier") for e in entries
        ),
        "id_types": sorted({type(e.get("id")).__name__ for e in entries}),
        # end_of_list_by_empty_page: does paging past the end give empty content?
        "offset_past_end": summarize(
            await probe(adapter, ref, fetcher, skip=10**6, limit=100), JobProvider.SMARTRECRUITERS
        ),
    }


async def workable_facts(adapter, ref, fetcher) -> dict[str, Any]:
    result = await probe(adapter, ref, fetcher)
    if (failed := unusable(JobProvider.WORKABLE, result)) is not None:
        return failed
    entries = entries_of(result.get("payload")) or []
    return {
        "listing_state": listing_state(JobProvider.WORKABLE, result),
        "entries": len(entries),
        "shortcode_in_list": all("shortcode" in e for e in entries),
        # single_response_complete: is there any paging hint, or is this all?
        "description_present_with_details": any(e.get("description") for e in entries),
        "published_on_in_list": any("published_on" in e for e in entries),
        "id_types": sorted({type(e.get("shortcode")).__name__ for e in entries}),
    }


async def recruitee_facts(adapter, ref, fetcher) -> dict[str, Any]:
    result = await probe(adapter, ref, fetcher)
    if (failed := unusable(JobProvider.RECRUITEE, result)) is not None:
        return failed
    entries = entries_of(result.get("payload")) or []
    return {
        "listing_state": listing_state(JobProvider.RECRUITEE, result),
        "entries": len(entries),
        "careers_url_in_list": all("careers_url" in e for e in entries),
        "employment_type_code_in_list": any("employment_type_code" in e for e in entries),
        "published_at_in_list": any("published_at" in e for e in entries),
        "id_types": sorted({type(e.get("id")).__name__ for e in entries}),
    }


async def workday_facts(adapter, ref, fetcher) -> dict[str, Any]:
    first = await probe(adapter, ref, fetcher, skip=0, limit=20)
    if (failed := unusable(JobProvider.WORKDAY, first)) is not None:
        return failed
    payload = first["payload"]
    entries = entries_of(payload) or []
    total = payload.get("total")
    raw_second = await probe(adapter, ref, fetcher, skip=20, limit=20)
    second_payload = raw_second.get("payload")
    # Read before summarize(), which drops the payload.
    second_total = second_payload.get("total") if isinstance(second_payload, dict) else None
    second = summarize(raw_second, JobProvider.WORKDAY)
    # end_of_list_by_empty_page: one page past the reported total.
    past = summarize(
        await probe(adapter, ref, fetcher, skip=(total or len(entries)) + 20, limit=20),
        JobProvider.WORKDAY,
    )
    over = await probe(adapter, ref, fetcher, skip=0, limit=21)
    return {
        "listing_state": listing_state(JobProvider.WORKDAY, first),
        "entries": len(entries),
        # total_field_verified: is `total` the whole board, and only on page 1?
        "total_on_first_page": total,
        "second_page": {
            "entries": second.get("entries"),
            "listing_state": second.get("listing_state"),
        },
        "second_page_total": second_total,
        "past_end_page": {"entries": past.get("entries"), "status": past.get("status")},
        # MAX_PAGE_SIZE in app/ats/workday.py rests on this being refused.
        "limit_21_status": over.get("status", over.get("fetch_error")),
        "ids_derivable": sum(
            adapter._entry_id(e) is not None for e in entries if isinstance(e, dict)
        ),
        "location_counts_not_places": sum(
            1 for e in entries if isinstance(e, dict) and "Locations" in str(e.get("locationsText"))
        ),
    }


async def icims_facts(adapter, ref, fetcher) -> dict[str, Any]:
    first = await probe(adapter, ref, fetcher, skip=0)
    if (failed := unusable(JobProvider.ICIMS, first)) is not None:
        return failed
    pages = [first["payload"]]
    while pages[-1]["has_next"] and len(pages) < DEFAULT_JOB_BOARD_POLICY.max_pages_per_board:
        nxt = await probe(adapter, ref, fetcher, skip=len(pages))
        if listing_state(JobProvider.ICIMS, nxt) not in USABLE_STATES:
            break
        pages.append(nxt["payload"])
    ids = [card["id"] for page in pages for card in page["cards"]]
    # end_of_list: what a page past the last one returns (empty, or a repeat?).
    past = await probe(adapter, ref, fetcher, skip=len(pages) + 5)
    past_payload = past.get("payload") or {}
    return {
        "listing_state": listing_state(JobProvider.ICIMS, first),
        "entries": len(first["payload"]["cards"]),
        "pages_read": len(pages),
        "last_page_has_no_next": not pages[-1]["has_next"],
        "cards_total": len(ids),
        "duplicate_ids_across_pages": len(ids) - len(set(ids)),
        "past_end_page": {
            "status": past.get("status", past.get("fetch_error")),
            "cards": len(past_payload.get("cards", [])) if past_payload else None,
            "repeats_seen_ids": bool(past_payload)
            and bool({c["id"] for c in past_payload["cards"]} & set(ids)),
        },
    }


FACTS = {
    JobProvider.GREENHOUSE: greenhouse_facts,
    JobProvider.LEVER: lever_facts,
    JobProvider.ASHBY: ashby_facts,
    JobProvider.SMARTRECRUITERS: smartrecruiters_facts,
    JobProvider.WORKABLE: workable_facts,
    JobProvider.RECRUITEE: recruitee_facts,
    JobProvider.WORKDAY: workday_facts,
    JobProvider.ICIMS: icims_facts,
}


def _swapped(provider: JobProvider, token: str) -> str:
    """The token with its case swapped. A Workday tenant is a host label
    (case-insensitive by definition), so only its site is swapped."""
    if provider is JobProvider.WORKDAY and "/" in token:
        tenant, site = token.split("/", 1)
        return f"{tenant}/{site.swapcase()}"
    return token.swapcase()


def _missing(provider: JobProvider, token: str) -> str:
    """A board that does not exist. For Workday, an unknown site on the same
    tenant: an unknown tenant would just be a host that does not resolve."""
    name = f"nonexistent-{secrets.token_hex(6)}"
    if provider is JobProvider.WORKDAY and "/" in token:
        return f"{token.split('/', 1)[0]}/{name}"
    return name


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("provider", choices=[p.value for p in FACTS])
    parser.add_argument("token")
    parser.add_argument("--region", default=GLOBAL_REGION)
    args = parser.parse_args()

    provider = JobProvider(args.provider)
    adapter = default_adapters()[provider]
    ref = BoardRef(provider, args.token, args.region)
    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY)
    try:
        swapped = BoardRef(provider, _swapped(provider, args.token), args.region)
        missing = BoardRef(provider, _missing(provider, args.token), args.region)
        report = {
            "provider": provider.value,
            "board": await FACTS[provider](adapter, ref, fetcher),
            # Token case: do these two give the same board? (board_key folding)
            "case_swapped_token": summarize(await probe(adapter, swapped, fetcher), provider),
            # empty_listing_authoritative: a board that does not exist - 404, or 200 + no jobs?
            "nonexistent_board": summarize(await probe(adapter, missing, fetcher), provider),
        }
    finally:
        await fetcher.aclose()
    print(json.dumps(report, indent=2, default=str))
    if report["board"]["listing_state"] not in USABLE_STATES:
        # The board itself could not be read: the numbers above are absent on
        # purpose, and the run must not look like a success to a shell script.
        sys.exit(2)


if __name__ == "__main__":
    asyncio.run(main())
