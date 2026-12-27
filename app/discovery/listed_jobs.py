"""Jobs listed on another job site (Himalayas) that names the employer but not
its website: the employer's own job board has to carry the very same job. Pure.

A company's name proves nothing, there are many Acmes. The same title with the
same text on a board under that name does: on 2026-12-27, 10 employers had one
and the texts matched by 99% or more."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from app.discovery.company_candidates import names_wide_area
from app.domain.job_board import BoardRef, JobProvider, NormalizedJob, WorkplaceType

# Providers whose boards are named after the company and read in one request.
# Not Workable: it refuses a burst of guesses (429), which the real reads of
# its boards would pay for, and its public search already covers them all.
_NAMED_BOARDS = (
    JobProvider.GREENHOUSE,
    JobProvider.LEVER,
    JobProvider.ASHBY,
    JobProvider.RECRUITEE,
)
_LEGAL_ENDING = re.compile(
    r"[ ,.-]+(?:inc|llc|ltd|limited|gmbh|company|corp|corporation)\.?$", re.I
)
_RUN = 5  # words
_MIN_RUNS = 30
_MIN_SHARED = 0.6


def boards_named(company: str, slug: str) -> list[BoardRef]:
    """Where the company's own board would be, if it has one. Guesses to
    check, never proof."""
    names = (slug, _LEGAL_ENDING.sub("", company))
    tokens = dict.fromkeys(re.sub(r"[^a-z0-9]", "", name.lower()) for name in names)
    return [BoardRef(p, token) for token in tokens if len(token) >= 3 for p in _NAMED_BOARDS]


def same_job(listed: NormalizedJob, own: NormalizedJob) -> bool:
    if _words(listed.title) != _words(own.title):
        return False
    ours, theirs = _runs(listed.description_text), _runs(own.description_text)
    fewer = min(len(ours), len(theirs))
    return fewer >= _MIN_RUNS and len(ours & theirs) / fewer >= _MIN_SHARED


def as_listed(
    jobs: Sequence[NormalizedJob], listings: Sequence[NormalizedJob]
) -> tuple[list[NormalizedJob], bool]:
    """The board's jobs, and whether any is one of `listings`. Those keep the
    employer's own facts but take the listing's link: the site's terms ask for
    it. A place the employer leaves open ("Remote") is the listing's too."""
    shown: list[NormalizedJob] = []
    for own in jobs:
        listed = next((item for item in listings if same_job(item, own)), None)
        if listed is None:
            shown.append(own)
            continue
        job = replace(own, source_url=listed.source_url)
        if own.country is None and not names_wide_area(own):
            job = replace(
                job,
                locations=listed.locations,
                country=listed.country,
                workplace_type=WorkplaceType.REMOTE,
            )
        shown.append(job)
    return shown, any(job is not own for job, own in zip(shown, jobs, strict=True))


def _words(text: str | None) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _runs(text: str | None) -> set[tuple[str, ...]]:
    words = _words(text)
    return {tuple(words[i : i + _RUN]) for i in range(len(words) - _RUN + 1)}
