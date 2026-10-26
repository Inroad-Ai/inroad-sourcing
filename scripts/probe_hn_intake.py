"""Live probe of the Hacker News reader (app/services/hn_client.py) against
the real official API. Run by a person; never in CI. Read-only and bounded
by the production HnIntakePolicy budget; nothing is stored.

Finds the latest "Who is hiring?" thread (or reads the one given), reads all
of its top-level posts once, and prints counts only - no post text, company
name or link - so the result can be committed as evidence.

    uv run python scripts/probe_hn_intake.py [--thread-id 49522897] \
        [--out docs/signals/validation/evidence/hn-intake-probe.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.hn_client import HnClient, HnFetchError  # noqa: E402


async def probe(thread_id: int | None) -> dict[str, Any]:
    client = HnClient()
    budget = client.budget()
    started = time.monotonic()
    try:
        thread = (
            await client.thread(thread_id, budget)
            if thread_id is not None
            else await client.latest_hiring_thread(budget)
        )
    except HnFetchError as exc:
        return {"failed": exc.code.value, "requests_made": budget.requests_made}
    if thread is None:
        return {"thread": None, "requests_made": budget.requests_made}
    thread_requests = budget.requests_made

    batch = await client.posts(thread, thread.item.kids, budget)
    return {
        "thread_id": thread.item.id,
        "thread_month": thread.month.isoformat(),
        "top_level_ids": len(thread.item.kids),
        "posts": len(batch.posts),
        "post_status": dict(Counter(post.status.value for post in batch.posts)),
        "posts_with_any_link": sum(1 for post in batch.posts if post.links),
        "removed": len(batch.removed),
        "skipped": len(batch.skipped),
        "unfetched": len(batch.unfetched),
        "stopped_by": batch.stopped_by.value if batch.stopped_by else None,
        "requests_to_find_thread": thread_requests,
        "requests_made": budget.requests_made,
        "seconds": round(time.monotonic() - started, 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--thread-id", type=int, help="read this thread instead of the latest")
    parser.add_argument("--out", type=Path, help="write the counts here as JSON")
    args = parser.parse_args()

    result = json.dumps(asyncio.run(probe(args.thread_id)), indent=2, sort_keys=True)
    print(result)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(result + "\n")


if __name__ == "__main__":
    main()
