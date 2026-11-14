"""Run the investor portfolio intake once, now, against DATABASE_URL -
every investor regardless of when it was last read, regardless of
PORTFOLIO_INTAKE_ENABLED. Run by a person; never in CI. Reads the real
investor pages and company sites, and writes to that database.

    DATABASE_URL=postgresql+asyncpg://.../inroad_sourcing_dev \\
        uv run python scripts/run_portfolio_intake_once.py [--board-checks N]
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.logging import configure_logging  # noqa: E402
from app.services.portfolio_intake import PortfolioIntake  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--board-checks", type=int, default=60)
    args = parser.parse_args()
    configure_logging()
    report = await PortfolioIntake(board_checks=args.board_checks).run(force=True)
    print(json.dumps(dataclasses.asdict(report), indent=2, default=str))


if __name__ == "__main__":
    asyncio.run(main())
