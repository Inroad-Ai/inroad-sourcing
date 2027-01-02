"""Checking the primer and choosing its sources. A sentence without a real
source, or with a number its sources do not have, is removed. Pure."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from app.pipelines.industry_explore.schemas.answers import PrimerAnswer
from app.pipelines.industry_explore.schemas.package import (
    Company,
    Counts,
    Event,
    PrimerSection,
    PrimerSentence,
    PrimerSource,
    Problem,
)
from app.pipelines.industry_explore.shared.text import clip

_NUMBER = re.compile(r"\d[\d,.]*")


@dataclass(frozen=True)
class Source:
    n: int
    title: str
    text: str
    url: str | None
    on: date | None

    def ref(self) -> PrimerSource:
        return PrimerSource(n=self.n, title=self.title, url=self.url, on=self.on)


def choose_sources(
    *,
    industry_name: str,
    counts: Counts | None,
    problems: Sequence[Problem],
    companies: Sequence[Company],
    events: Sequence[Event],
    limit: int,
) -> list[Source]:
    """Our counts first, then a company of each problem in turn (shared
    problems come first in `problems`), then the newest events, until
    `limit`."""
    found: list[Source] = []

    def add(title: str, text: str, url: str | None, on: date | None) -> None:
        if len(found) < limit:
            found.append(Source(len(found) + 1, clip(title, 120), clip(text, 600), url, on))

    if counts is not None:
        parts = [f"Introlee knows {counts.companies} companies in {industry_name}."]
        if counts.funding_rounds_12m is not None:
            parts.append(f"{counts.funding_rounds_12m} funding rounds in the last 12 months.")
        if counts.hiring_posts_90d is not None:
            parts.append(f"{counts.hiring_posts_90d} hiring posts in the last 90 days.")
        add(f"Introlee counts, {counts.read_on.isoformat()}", " ".join(parts), None, counts.read_on)

    by_domain = {c.domain: c for c in companies}
    queues = [
        [by_domain[d] for d in p.domains if d in by_domain] for p in problems if p.kind != "unknown"
    ]
    while any(queues) and len(found) < limit - 4:
        for queue in queues:
            if queue and len(found) < limit - 4:
                c = queue.pop(0)
                problem = f" Problem: {c.problem}." if c.problem else ""
                add(
                    c.name,
                    f'{c.one_line or ""}{problem} In its own words: "{c.quote}"',
                    c.quote_url,
                    None,
                )
    for event in events:
        add(event.company_name, event.title, event.source_url, event.happened_on)
    return found


def check(answer: PrimerAnswer, sources: Sequence[Source]) -> tuple[list[PrimerSection], set[int]]:
    """The sections with only sentences that pass, and the sources used."""
    by_n = {s.n: s for s in sources}
    used: set[int] = set()
    sections: list[PrimerSection] = []
    for section in answer.sections:
        kept: list[PrimerSentence] = []
        for sentence in section.sentences:
            cited = [n for n in dict.fromkeys(sentence.sources) if n in by_n]
            if not cited or len(cited) != len(set(sentence.sources)):
                continue
            text = " ".join(by_n[n].text + " " + by_n[n].title for n in cited)
            if any(number.rstrip(".,") not in text for number in _NUMBER.findall(sentence.text)):
                continue
            kept.append(PrimerSentence(text=clip(sentence.text, 400), sources=cited))
            used.update(cited)
        if kept:
            sections.append(PrimerSection(heading=clip(section.heading, 80), sentences=kept))
    return sections, used
