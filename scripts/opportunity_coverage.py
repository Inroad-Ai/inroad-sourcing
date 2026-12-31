"""Coverage report for the opportunity index (app/pipelines/job_seeker/),
against DATABASE_URL, which must be a local database. Writes report.json and
report.md to --out. With --project, runs the projection first (writes only the
opportunity index tables) until it has caught up or --budget seconds pass.

    DATABASE_URL=... uv run python scripts/opportunity_coverage.py --project
    (or: inroad-docs/local/introlee-local.sh coverage signals --project)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.database import async_session_factory  # noqa: E402
from app.core.settings import settings  # noqa: E402
from app.pipelines.job_seeker.services import coverage_report, projection  # noqa: E402


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", action="store_true")
    parser.add_argument("--budget", type=float, default=1800.0)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M")
    parser.add_argument(
        "--out", type=Path, default=Path.home() / ".inroad-local" / "coverage" / stamp
    )
    args = parser.parse_args(argv)
    if urlsplit(settings.database_url).hostname not in ("localhost", "127.0.0.1"):
        print("REFUSING: DATABASE_URL is not a local database")
        return 2
    if args.project:
        stats = await projection.run(async_session_factory, budget_seconds=args.budget)
        print("projected:", stats)
    async with async_session_factory() as db:
        report = await coverage_report.build(db)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=2, default=str))
    text = coverage_report.markdown(report)
    (args.out / "report.md").write_text(text)
    print(text)
    print(f"written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
