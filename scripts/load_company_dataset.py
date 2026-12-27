"""Loads the merged company CSV into sourcing.register_discoveries, by hand.
Only rows with a usable domain that no existing lead has. A dry run unless
--apply is given; safe to run again (known domains are skipped).

    uv run python scripts/load_company_dataset.py ../datasets/companies_final.csv
    uv run python scripts/load_company_dataset.py ../datasets/companies_final.csv \\
        --source yc --limit 500 --apply

Undo: delete from sourcing.register_discoveries where source = 'company_dataset'
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.engine import make_url  # noqa: E402

from app.core.database import async_session_factory, engine  # noqa: E402
from app.core.settings import settings  # noqa: E402
from app.db import register_discoveries as register_db  # noqa: E402
from app.discovery.company_dataset import COLUMNS, RowSkipped, map_row  # noqa: E402
from app.domain.register_discovery import RegisterEntry  # noqa: E402

BATCH = 5000
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def listed_domains(path: Path) -> set[str]:
    """Every domain as the CSV gives it, whichever source it came from."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {row["domain"].strip().lower() for row in csv.DictReader(handle)}


def read_entries(path: Path, source: str | None, counts: Counter[str]) -> Iterator[RegisterEntry]:
    csv.field_size_limit(10_000_000)
    listed = listed_domains(path)
    seen: set[str] = set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = COLUMNS - set(reader.fieldnames or ())
        if missing:
            raise SystemExit(f"The CSV lacks columns: {', '.join(sorted(missing))}")
        for row in reader:
            if source and source not in row["sources"].split("|"):
                continue
            counts["read"] += 1
            try:
                entry = map_row(row)
            except RowSkipped as skipped:
                counts[f"skipped_{skipped}"] += 1
                continue
            # 'corp.roblox.com' cut to 'roblox.com', which has a row of its own.
            if "listed_domain" in entry.raw_data:
                if entry.external_id in listed:
                    counts["skipped_main_site_in_file"] += 1
                    continue
                counts["cut_to_main_site"] += 1
            if entry.external_id in seen:
                counts["skipped_repeat_in_file"] += 1
                continue
            seen.add(entry.external_id)
            yield entry


async def load(path: Path, *, source: str | None, limit: int | None, apply: bool) -> Counter[str]:
    counts: Counter[str] = Counter()

    async def flush(batch: list[RegisterEntry]) -> None:
        async with async_session_factory() as db:
            known = await register_db.existing_domains(db, [e.external_id for e in batch])
            new = [e for e in batch if e.external_id not in known]
            counts["skipped_already_in_db"] += len(batch) - len(new)
            if limit is not None:
                new = new[: limit - counts["new"]]
            counts["new"] += len(new)
            if apply:
                counts["inserted"] += await register_db.insert_batch(db, new)
                await db.commit()

    batch: list[RegisterEntry] = []
    for entry in read_entries(path, source, counts):
        batch.append(entry)
        if len(batch) == BATCH:
            await flush(batch)
            batch = []
            if limit is not None and counts["new"] >= limit:
                return counts
    if batch:
        await flush(batch)
    return counts


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("csv", type=Path)
    parser.add_argument("--source", help="only rows this source contributed to, e.g. yc")
    parser.add_argument("--limit", type=positive, help="stop after this many new leads")
    parser.add_argument("--apply", action="store_true", help="write; without it nothing is stored")
    parser.add_argument("--allow-remote", action="store_true", help="allow a non-local database")
    args = parser.parse_args()

    url = make_url(settings.database_url)
    if args.apply and url.host not in LOCAL_HOSTS and not args.allow_remote:
        raise SystemExit(f"{url.host} is not a local database; pass --allow-remote to write to it.")
    print(
        f"{'WRITING to' if args.apply else 'Dry run against'} {url.host}:{url.port}/{url.database}"
    )
    try:
        counts = await load(args.csv, source=args.source, limit=args.limit, apply=args.apply)
    finally:
        await engine.dispose()
    for name, count in counts.items():
        print(f"  {name:24} {count:>9,}")


if __name__ == "__main__":
    asyncio.run(main())
