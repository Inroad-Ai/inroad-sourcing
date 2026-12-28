"""What code checks in the sort model's answer. A company in the wrong
industry is worse than a missing one, so anything unsure is not accepted."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.pipelines.industry_explore.core.industry_list import CORE_SCOPE, Industry
from app.pipelines.industry_explore.core.policy import IndustryRefreshPolicy
from app.pipelines.industry_explore.schemas.answers import SortAnswer
from app.pipelines.industry_explore.shared.text import clip, quote_found, squash


def cut(quote: str, limit: int) -> str:
    """A shorter quote that is still the same words in the same order: cut
    on a word, no ellipsis added."""
    value = squash(quote)
    if len(value) <= limit:
        return value
    return value[:limit].rsplit(" ", 1)[0]


@dataclass(frozen=True)
class SortInput:
    number: int
    domain: str
    name: str
    text: str
    url: str | None
    content_hash: str


def labels_from(
    answer: SortAnswer,
    batch: Mapping[int, SortInput],
    *,
    policy: IndustryRefreshPolicy,
    model: str | None,
    allowed: Mapping[str, Industry],
    scope: str = CORE_SCOPE,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Rows for industry_labels, and how many of each verdict. A number the
    model skipped gets no row, so it is asked again on another day."""
    rows: list[dict[str, Any]] = []
    counts = {"accepted": 0, "none": 0, "rejected": 0}
    seen: set[int] = set()
    for label in answer.labels:
        item = batch.get(label.number)
        if item is None or label.number in seen:
            continue
        seen.add(label.number)
        base: dict[str, Any] = {
            "domain": item.domain,
            "scope": scope,
            "content_hash": item.content_hash,
            "model": model,
            "industry_slug": None,
            "sub_industry": None,
            "problem": None,
            "one_line": None,
            "quote": None,
            "quote_url": None,
            "charge": None,
        }
        industry = allowed.get(label.industry or "")
        if label.industry is None:
            verdict = "none"
        elif industry is None or not quote_found(label.quote, item.text):
            verdict = "rejected"
        else:
            verdict = "accepted"
            sub = label.sub_industry if label.sub_industry in industry.sub_slugs() else None
            # Kept only when its words are in the company's own text, the same
            # proof the industry quote needs.
            charge = (
                cut(label.charge, policy.max_quote_chars)
                if label.charge and quote_found(label.charge, item.text)
                else None
            )
            base |= {
                "industry_slug": industry.slug,
                "sub_industry": sub,
                "problem": clip(label.problem, policy.max_problem_chars) or None,
                "one_line": clip(label.one_line, policy.max_one_line_chars) or None,
                "quote": cut(label.quote or "", policy.max_quote_chars),
                "quote_url": item.url,
                "charge": charge,
            }
        counts[verdict] += 1
        rows.append({**base, "verdict": verdict})
    return rows, counts
