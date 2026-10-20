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

from app.ats.registry import default_adapters  # noqa: E402
from app.domain.budget import JobBoardBudget  # noqa: E402
from app.domain.job_board import (  # noqa: E402
    DEFAULT_JOB_BOARD_POLICY,
    GLOBAL_REGION,
    BoardRef,
    JobProvider,
)
from app.net.fetcher import FetchError, SafeFetcher  # noqa: E402

_UUID_TAIL = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


async def probe(adapter, ref: BoardRef, fetcher: SafeFetcher, **url_kwargs) -> dict[str, Any]:
    budget = JobBoardBudget(DEFAULT_JOB_BOARD_POLICY)
    url = adapter.listing_url(ref, **url_kwargs)
    try:
        response = await fetcher.fetch(url, budget=budget, allowed_hosts=adapter.allowed_hosts(ref))
    except FetchError as exc:
        return {"url": url, "fetch_error": exc.reason.value}
    result: dict[str, Any] = {
        "url": url,
        "status": response.status_code,
        "content_type": response.content_type,
        "bytes": response.raw_size_bytes,
    }
    try:
        result["payload"] = json.loads(response.body)
    except ValueError:
        result["payload"] = None
    return result


def entries_of(payload: Any) -> list[Any] | None:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("jobs"), list):
        return payload["jobs"]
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


FACTS = {
    JobProvider.GREENHOUSE: greenhouse_facts,
    JobProvider.LEVER: lever_facts,
    JobProvider.ASHBY: ashby_facts,
}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("provider", choices=[p.value for p in JobProvider])
    parser.add_argument("token")
    parser.add_argument("--region", default=GLOBAL_REGION)
    args = parser.parse_args()

    provider = JobProvider(args.provider)
    adapter = default_adapters()[provider]
    ref = BoardRef(provider, args.token, args.region)
    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY)
    try:
        swapped = BoardRef(provider, args.token.swapcase(), args.region)
        missing = BoardRef(provider, f"nonexistent-{secrets.token_hex(6)}", args.region)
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
