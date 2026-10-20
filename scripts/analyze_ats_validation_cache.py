"""Offline re-analysis of responses cached by validate_ats_provider_extended.py.

Makes NO network requests: it only reads the --cache-dir the probe filled. It
exists so every "offline re-analysis" claim in docs/ats-validation/REPORT.md
can be reproduced from the cached bytes:

- Lever: is the listing order deterministic (between two walks, and against
  the un-paged listing)? how much of a posting's text lives in the fields the
  adapter does not read (`lists`, `additionalPlain`)?
- Greenhouse: would unescaping entity-escaped `content` remove the residual
  markup, and what would that do to the scan's HTML budget?
- Ashby: how do `descriptionHtml` and `descriptionPlain` compare, and does a
  case-swapped token reach the same board?
- every provider: how the raw enumerated values map through the service's
  normalizers (values that map to None are data the service drops).

    uv run python scripts/analyze_ats_validation_cache.py --cache-dir /tmp/ats \
        greenhouse:gitlab greenhouse:stripe lever:palantir ashby:ramp

Only aggregates are printed - never job text."""

from __future__ import annotations

import argparse
import collections
import json
import statistics
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from validate_ats_provider_extended import cache_key  # noqa: E402

from app.ats import normalize  # noqa: E402
from app.ats.registry import default_adapters  # noqa: E402
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, BoardRef, JobProvider  # noqa: E402


class Cache:
    def __init__(self, directory: Path) -> None:
        self._dir = directory

    def load(self, provider: JobProvider, token: str, repeat: int = 0, **url_kwargs: Any) -> Any:
        url = default_adapters()[provider].listing_url(BoardRef(provider, token), **url_kwargs)
        path = self._dir / f"{cache_key(url, repeat)}.body"
        return json.loads(path.read_bytes()) if path.exists() else None

    def lever_walk(self, token: str, repeat: int) -> list[dict[str, Any]] | None:
        size = DEFAULT_JOB_BOARD_POLICY.page_size
        entries: list[dict[str, Any]] = []
        while True:
            page = self.load(JobProvider.LEVER, token, repeat, skip=len(entries), limit=size)
            if page is None:
                return None  # that walk was not cached
            if not page:
                return entries
            entries += page


def mapped(values: list[Any], normalizer: Any) -> dict[str, Any]:
    counts = collections.Counter(values)
    return {
        str(raw): {"count": n, "maps_to": getattr(normalizer(raw), "value", None)}
        for raw, n in counts.most_common()
    }


def greenhouse(cache: Cache, token: str) -> dict[str, Any]:
    payload = cache.load(JobProvider.GREENHOUSE, token)
    jobs = payload["jobs"]
    current = [normalize.describe(j["content"])[0] for j in jobs]
    fixed = [normalize.describe(normalize.unescape_markup(j["content"]))[0] for j in jobs]

    def residual(texts: list[str | None]) -> int:
        return sum(1 for t in texts if t and ("&lt;" in t or "&gt;" in t or "</" in t))

    budget = DEFAULT_JOB_BOARD_POLICY.max_html_chars_per_scan
    remaining = budget
    skipped = 0
    html_chars = 0
    for job in jobs:
        raw = normalize.unescape_markup(job["content"])
        charged = min(len(raw), normalize._MAX_HTML_INPUT_CHARS) if "<" in raw else 0
        html_chars += charged
        if charged > remaining:
            skipped += 1
        else:
            remaining -= charged
    return {
        "jobs": len(jobs),
        "residual_markup_without_unescape": residual(current),
        "residual_markup_with_unescape": residual(fixed),
        "html_chars_once_unescaped": html_chars,
        "html_budget": budget,
        "descriptions_the_budget_would_skip": skipped,
    }


def lever(cache: Cache, token: str) -> dict[str, Any]:
    first, second = cache.lever_walk(token, 0), cache.lever_walk(token, 1)
    default = cache.load(JobProvider.LEVER, token, skip=0)
    walked = first or []
    ids = lambda xs: [x["id"] for x in xs]  # noqa: E731
    plain = [len(e.get("descriptionPlain") or "") for e in walked]
    lists = [
        sum(len(x.get("text", "")) + len(x.get("content", "")) for x in e.get("lists") or [])
        for e in walked
    ]
    additional = [len(e.get("additionalPlain") or "") for e in walked]
    facts: dict[str, Any] = {
        "jobs": len(walked),
        "order_identical_to_unpaged_listing": default is not None and ids(walked) == ids(default),
        "second_walk_cached": second is not None,
        "order_and_content_identical_between_walks": second is not None and walked == second,
        "avg_chars_descriptionPlain": round(statistics.mean(plain)) if plain else None,
        "avg_chars_in_lists": round(statistics.mean(lists)) if lists else None,
        "avg_chars_additionalPlain": round(statistics.mean(additional)) if additional else None,
        "entries_with_lists": sum(1 for e in walked if e.get("lists")),
        "commitment": mapped(
            [(e.get("categories") or {}).get("commitment") for e in walked],
            normalize.employment_type,
        ),
        "workplaceType": mapped([e.get("workplaceType") for e in walked], normalize.workplace_type),
    }
    return facts


def ashby(cache: Cache, token: str) -> dict[str, Any]:
    payload = cache.load(JobProvider.ASHBY, token)
    jobs = payload["jobs"]
    html_chars = sum(len(j.get("descriptionHtml") or "") for j in jobs)
    plain_chars = sum(len(j.get("descriptionPlain") or "") for j in jobs)
    from_html = [normalize.describe(j.get("descriptionHtml"))[0] for j in jobs]
    from_plain = [normalize.describe(j.get("descriptionPlain"))[0] for j in jobs]
    same = sum(
        1 for a, b in zip(from_html, from_plain, strict=True) if a and b and a.split() == b.split()
    )
    swapped = cache.load(JobProvider.ASHBY, token.swapcase())
    return {
        "jobs": len(jobs),
        "descriptionHtml_chars": html_chars,
        "descriptionPlain_chars": plain_chars,
        "html_budget": DEFAULT_JOB_BOARD_POLICY.max_html_chars_per_scan,
        "html_exceeds_budget": html_chars > DEFAULT_JOB_BOARD_POLICY.max_html_chars_per_scan,
        "descriptions_equal_whitespace_insensitively_html_vs_plain": same,
        "case_swapped_token_cached": swapped is not None,
        "case_swapped_same_ids": None
        if swapped is None
        else {j["id"] for j in swapped["jobs"]} == {j["id"] for j in jobs},
        "employmentType": mapped(
            [j.get("employmentType") for j in jobs], normalize.employment_type
        ),
        "workplaceType": mapped([j.get("workplaceType") for j in jobs], normalize.workplace_type),
    }


ANALYZERS = {JobProvider.GREENHOUSE: greenhouse, JobProvider.LEVER: lever, JobProvider.ASHBY: ashby}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("boards", nargs="+", help="provider:board, e.g. lever:palantir")
    parser.add_argument("--cache-dir", type=Path, required=True)
    args = parser.parse_args()
    cache = Cache(args.cache_dir)
    report: dict[str, Any] = {}
    for spec in args.boards:
        provider_name, _, token = spec.partition(":")
        provider = JobProvider(provider_name)
        report[spec] = ANALYZERS[provider](cache, token)
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
