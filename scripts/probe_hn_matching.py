"""Live probe of matching Hacker News hiring posts to company sites
(app/services/identity_matcher.py). Run by a person; never in CI. Reads one
thread from the official API, then for each post that names a company reads
robots.txt and the homepage of the site it links to. Nothing is stored.

Prints counts by decision and reason, and writes only those to --out, so
the result can be committed as evidence. --review also prints each
decision (company, domain, the site's own name) for checking by hand; that
table is never written to a file.

    uv run python scripts/probe_hn_matching.py --thread-id 49522897 [--limit 60] \
        [--review] [--out docs/signals/validation/evidence/hn-matching-2026-09.json]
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

from app.domain.budget import FeedBudget  # noqa: E402
from app.domain.signal_identity import Mention, ProofKind  # noqa: E402
from app.services.hn_client import HnClient  # noqa: E402
from app.services.identity_matcher import MatchResult, SiteNameMatcher  # noqa: E402
from app.signals.hn_claims import mention_of  # noqa: E402

CONCURRENCY = 4


async def probe(thread_id: int, limit: int | None) -> tuple[dict[str, Any], list[tuple]]:
    client = HnClient()
    read_budget = client.budget()
    thread = await client.thread(thread_id, read_budget)
    if thread is None:
        raise SystemExit("not a live 'Who is hiring?' thread")
    batch = await client.posts(thread, thread.item.kids, read_budget)
    mentions = [m for m in (mention_of(post) for post in batch.posts) if m is not None]
    mentions = mentions[:limit] if limit else mentions

    matcher = SiteNameMatcher()
    budget = FeedBudget(max_requests=6 * len(mentions) + 10, deadline_seconds=1200.0)
    semaphore = asyncio.Semaphore(CONCURRENCY)
    started = time.monotonic()

    async def one(mention: Mention) -> tuple[Mention, MatchResult]:
        async with semaphore:
            return mention, await matcher.match(mention, budget)

    results = await asyncio.gather(*(one(mention) for mention in mentions))
    counts = {
        "thread_id": thread.item.id,
        "posts_read": len(batch.posts),
        "mentions_matched": len(results),
        "status": dict(Counter(r.resolution.status.value for _, r in results)),
        "reason": dict(Counter(r.reason for _, r in results)),
        "site_requests": budget.requests_made,
        "seconds": round(time.monotonic() - started, 1),
    }
    review = [
        (
            m.name,
            r.resolution.domain or "-",
            r.resolution.status.value,
            r.reason,
            next(
                (
                    f"{s.kind.value}: {s.value}"
                    for s in r.resolution.proof
                    if s.kind in (ProofKind.SITE_NAME, ProofKind.SITE_TITLE)
                ),
                "-",
            ),
        )
        for m, r in results
    ]
    return counts, review


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--thread-id", type=int, required=True)
    parser.add_argument("--limit", type=int, help="match at most this many posts")
    parser.add_argument("--review", action="store_true", help="print every decision")
    parser.add_argument("--out", type=Path, help="write the counts here as JSON")
    args = parser.parse_args()

    counts, review = asyncio.run(probe(args.thread_id, args.limit))
    if args.review:
        for row in sorted(review, key=lambda row: (row[2], row[3], row[0].lower())):
            print(" | ".join(row))
    result = json.dumps(counts, indent=2, sort_keys=True)
    print(result)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(result + "\n")


if __name__ == "__main__":
    main()
