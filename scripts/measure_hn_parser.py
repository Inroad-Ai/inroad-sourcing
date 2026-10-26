"""Offline measurement of the Hacker News "Who is hiring?" parser
(app/signals/hn.py). Makes no request: it reads a file a person saved. Run by
hand; never in CI.

Input is JSON Lines, one official API item body per line
(`https://hacker-news.firebaseio.com/v0/item/<id>.json`): the thread first,
then its top-level comments in any order. Output is counts only - no post
text, company name or link is written, so the result can be committed as
evidence.

    uv run python scripts/measure_hn_parser.py thread.jsonl \
        --out docs/signals/validation/evidence/hn-parser-2026-09.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.signals.hn import (  # noqa: E402
    HnItem,
    HnParseError,
    PostParseStatus,
    hiring_thread_month,
    parse_item,
    parse_post,
)


def measure(lines: list[bytes]) -> dict[str, Any]:
    if not lines:
        raise SystemExit("empty input: the first line must be the thread")
    thread = parse_item(lines[0])
    month = hiring_thread_month(thread) if thread is not None else None
    if thread is None or month is None:
        raise SystemExit("the first line is not a live 'Who is hiring?' thread")

    items: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    links: Counter[str] = Counter()
    for line in lines[1:]:
        item = _item(line, items)
        if item is None:
            continue
        post = parse_post(item, thread_id=thread.id)
        if post is None:
            items["not_a_post"] += 1
            continue
        items["posts"] += 1
        statuses[post.status.value] += 1
        if post.links:
            links["posts_with_any_link"] += 1
        if any(link.board is not None for link in post.links):
            links["posts_with_ats_board_link"] += 1
        if post.status is PostParseStatus.PARSED and post.links:
            links["parsed_posts_with_any_link"] += 1

    posts = items["posts"]
    return {
        "thread_id": thread.id,
        "thread_month": month.isoformat(),
        "top_level_ids_in_thread": len(thread.kids),
        "lines_read": len(lines) - 1,
        "items": dict(items),
        "post_status": dict(statuses),
        "links": dict(links),
        "rates": {
            "parsed": _rate(statuses[PostParseStatus.PARSED.value], posts),
            "posts_with_any_link": _rate(links["posts_with_any_link"], posts),
            "posts_with_ats_board_link": _rate(links["posts_with_ats_board_link"], posts),
            "parsed_posts_with_any_link": _rate(links["parsed_posts_with_any_link"], posts),
        },
    }


def _item(line: bytes, items: Counter[str]) -> HnItem | None:
    try:
        item = parse_item(line)
    except HnParseError:
        items["malformed"] += 1
        return None
    if item is None:
        items["unknown_id"] += 1
        return None
    if not item.is_live:
        items["deleted_or_dead"] += 1
        return None
    return item


def _rate(count: int, total: int) -> float:
    return round(count / total, 3) if total else 0.0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("input", type=Path, help="JSON Lines: the thread, then its posts")
    parser.add_argument("--out", type=Path, help="write the counts here as JSON")
    args = parser.parse_args()

    lines = [line for line in args.input.read_bytes().splitlines() if line.strip()]
    result = json.dumps(measure(lines), indent=2, sort_keys=True)
    print(result)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(result + "\n")


if __name__ == "__main__":
    main()
