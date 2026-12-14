"""Live check of the free open-data intakes, by hand. Runs each source's real
service (app/services/open_source_intake.py) through SafeFetcher against the
real site, but stores into memory: nothing touches the database.

    uv run python scripts/probe_open_sources.py            # every source
    uv run python scripts/probe_open_sources.py gleif_lei  # just one
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain.register_discovery import RegisterEntry  # noqa: E402
from app.jobs.open_source_intakes import SCHEDULES  # noqa: E402
from app.net.fetcher import SafeFetcher  # noqa: E402
from app.services import open_source_intake  # noqa: E402


async def probe(schedule) -> tuple[str, str]:
    stored: list[RegisterEntry] = []

    async def store(entries: list[RegisterEntry]) -> int:
        stored.extend(entries)
        return len(entries)

    headers = schedule.headers() if schedule.headers is not None else None
    if schedule.headers is not None and not headers:
        return f"NO_KEY   {schedule.spec.source}", ""
    fetcher = SafeFetcher(schedule.policy, extra_headers=headers)
    try:
        outcome = await open_source_intake.run(
            schedule.spec, fetcher=fetcher, policy=schedule.policy, store=store
        )
    finally:
        await fetcher.aclose()
    with_domain = sum(1 for e in stored if e.domain)
    verdict = (
        "OK"
        if outcome.found and outcome.failed == 0
        else ("PARTIAL" if outcome.found else "FAILED")
    )
    line = (
        f"{verdict:8} {schedule.spec.source:22} requests={outcome.requests:<3} "
        f"failed={outcome.failed:<2} leads={outcome.found:<6} with_domain={with_domain}"
    )
    samples = "; ".join(
        f"{e.company_name} [{e.country or '-'}]{' ' + e.domain if e.domain else ''}"
        for e in stored[:3]
    )
    return line, samples


async def main(only: set[str]) -> None:
    for schedule in SCHEDULES:
        if only and schedule.spec.source not in only:
            continue
        try:
            line, samples = await probe(schedule)
        except Exception as exc:  # noqa: BLE001 - a probe reports, it never stops the others
            line, samples = f"ERROR    {schedule.spec.source:22} {type(exc).__name__}", ""
        print(line, flush=True)
        if samples:
            print(f"         e.g. {samples}", flush=True)


if __name__ == "__main__":
    asyncio.run(main(set(sys.argv[1:])))
