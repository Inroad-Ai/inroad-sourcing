#!/usr/bin/env bash
# Loads the company CSV into a database you name, step by step: checks the
# table, previews, asks, loads, counts. The URL is typed in, never stored.
#
#   ./scripts/load_company_dataset.sh                # every company
#   ./scripts/load_company_dataset.sh --source yc    # one source first
#   ./scripts/load_company_dataset.sh --limit 500    # a small batch first
set -euo pipefail
cd "$(dirname "$0")/.."

CSV="${CSV:-../datasets/companies_final.csv}"
[ -f "$CSV" ] || { echo "CSV not found: $CSV"; exit 1; }

read -rsp "Database URL (hidden while you type): " DATABASE_URL; echo
[ -n "$DATABASE_URL" ] || { echo "No URL given."; exit 1; }
# The app's driver is asyncpg, which spells these two differently.
DATABASE_URL="$(sed -E 's#^postgres(ql)?://#postgresql+asyncpg://#; s#([?&])sslmode=#\1ssl=#' <<<"$DATABASE_URL")"
export DATABASE_URL

count() {
  uv run python - <<'PY'
import asyncio
import sys

from sqlalchemy import text

from app.core.database import engine


async def main() -> None:
    async with engine.connect() as db:
        if not await db.scalar(text("select to_regclass('sourcing.register_discoveries')")):
            sys.exit("Table sourcing.register_discoveries is missing: run the migrations first.")
        row = (
            await db.execute(
                text(
                    "select count(*), count(*) filter (where source = 'company_dataset')"
                    " from sourcing.register_discoveries"
                )
            )
        ).one()
        print(f"  leads in the table: {row[0]:,} (from this dataset: {row[1]:,})")
    await engine.dispose()


try:
    asyncio.run(main())
except Exception as exc:
    sys.exit(f"Could not read the database: {type(exc).__name__}")
PY
}

echo "1/4 Checking the database"
count
echo "2/4 Preview (nothing is saved)"
uv run python scripts/load_company_dataset.py "$CSV" "$@"
read -rp "3/4 Save these rows to the database above? Type yes: " answer
[ "$answer" = "yes" ] || { echo "Stopped. Nothing was saved."; exit 0; }
uv run python scripts/load_company_dataset.py "$CSV" "$@" --apply --allow-remote
echo "4/4 Done"
count
