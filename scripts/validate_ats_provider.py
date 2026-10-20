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
only boards you are fine probing. What each fact decides is noted inline."""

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


def summarize(probe_result: dict[str, Any]) -> dict[str, Any]:
    entries = entries_of(probe_result.pop("payload", None))
    probe_result["entries"] = None if entries is None else len(entries)
    return probe_result


async def greenhouse_facts(adapter, ref, fetcher) -> dict[str, Any]:
    result = await probe(adapter, ref, fetcher)
    payload = result.get("payload")
    entries = entries_of(payload) or []
    meta = payload.get("meta") if isinstance(payload, dict) else None
    return {
        "entries": len(entries),
        "meta": meta,  # total_field_verified: is meta.total == entries on a >100 job board?
        "first_published_in_list": any("first_published" in e for e in entries),
        "company_name_in_list": any("company_name" in e for e in entries),
        "id_types": sorted({type(e.get("id")).__name__ for e in entries}),
    }


async def lever_facts(adapter, ref, fetcher) -> dict[str, Any]:
    first = await probe(adapter, ref, fetcher, skip=0)
    entries = entries_of(first.get("payload")) or []
    return {
        "default_page_size_no_limit": len(entries),  # is the list paged by default?
        "created_at_in_list": any("createdAt" in e for e in entries),
        "limit_1000": summarize(await probe(adapter, ref, fetcher, skip=0, limit=1000)),
        "limit_5": summarize(await probe(adapter, ref, fetcher, skip=0, limit=5)),
        # end_of_list_by_empty_page: does paging past the end give [] (not an error)?
        "skip_past_end": summarize(await probe(adapter, ref, fetcher, skip=10**6, limit=100)),
    }


async def ashby_facts(adapter, ref, fetcher) -> dict[str, Any]:
    result = await probe(adapter, ref, fetcher)
    entries = entries_of(result.get("payload")) or []
    with_id = [e for e in entries if isinstance(e, dict) and e.get("id")]
    matches = [
        e
        for e in with_id
        if (m := _UUID_TAIL.search(str(e.get("jobUrl", "")))) and m.group(0) == e["id"]
    ]
    return {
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
            "case_swapped_token": summarize(await probe(adapter, swapped, fetcher)),
            # empty_listing_authoritative: a board that does not exist - 404, or 200 + no jobs?
            "nonexistent_board": summarize(await probe(adapter, missing, fetcher)),
        }
    finally:
        await fetcher.aclose()
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    asyncio.run(main())
