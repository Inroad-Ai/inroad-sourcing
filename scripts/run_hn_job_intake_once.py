"""Run the Hacker News job-story intake once, now, against the database in
DATABASE_URL - the same work the cron does, regardless of
HN_JOB_INTAKE_ENABLED. Run by a person; never in CI. It reads the real HN API
and the company sites stories link to, and writes to that database.

Prints the run's report as JSON (counts only).

    DATABASE_URL=postgresql+asyncpg://.../inroad_sourcing_dev \\
        uv run python scripts/run_hn_job_intake_once.py
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.logging import configure_logging  # noqa: E402
from app.jobs.hn_job_intake import build_intake  # noqa: E402


async def main() -> None:
    configure_logging()
    report = await build_intake().run()
    print(json.dumps(dataclasses.asdict(report), indent=2, sort_keys=True, default=str))


if __name__ == "__main__":
    asyncio.run(main())
