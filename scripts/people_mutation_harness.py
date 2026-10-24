"""Mutation harness for the people (PR8) test suite - run by a person, never
in CI. It applies one source mutation at a time, runs the people tests, and
reports which mutations no test kills.

A mutation run is only meaningful against a known-good baseline, and a
mutation that leaks into the next run makes every later result wrong. So the
harness (DESIGN.md section 24.1):

- refuses to start if a previous run left a backup behind (a killed run),
  and restores from it with --recover;
- brings the test database to `alembic upgrade head`, rebuilds the people
  schema from its migrations (downgrade below it, upgrade back), reports any
  drift that repaired, and records a schema fingerprint (functions,
  triggers, constraints, indexes in `sourcing`) - `upgrade head` alone
  cannot see a function body an SQL mutation replaced in place, because
  the version table still says head;
- requires a green baseline, and on failure writes the full pytest output
  and diagnostics (alembic revision, fingerprint drift, leftover people rows,
  locks and open sessions) to --diagnostics before stopping;
- writes a backup of each file before mutating it, restores it in `finally`,
  and verifies the restore by sha256;
- after an SQL mutation, downgrades and re-upgrades so the database is
  rebuilt from the real migration, then re-checks the fingerprint;
- checks leftover people-table rows before and after every test run.

Mutations come from a Python file defining MUTATIONS, a list of
(path, old, new, label, is_sql) tuples; `old` must occur exactly once.

    uv run python scripts/people_mutation_harness.py MUTATIONS.py \\
        --diagnostics /tmp/people-mutation-diagnostics.txt
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
BACKUP_DIR = ROOT / ".mutation-backup"
TEST_DB = "inroad_sourcing_test"
# The revision before the people schema; downgrading here and back rebuilds
# every people object from the migrations.
PRE_PEOPLE_REVISION = "0e7063f774f7"
PEOPLE_TABLES = (
    "people_runs",
    "people_collection_states",
    "people_provider_attempts",
    "people_pages",
    "people_page_revisions",
    "people_page_observations",
    "persons",
    "person_affiliations",
    "person_roles",
    "contact_channels",
    "people_evidence",
    "person_listing_absences",
    "people_suppressions",
    "people_erasure_requests",
)

FINGERPRINT_SQL = """
SELECT 'fn:' || p.oid::regprocedure::text, pg_catalog.pg_get_functiondef(p.oid)
  FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = 'sourcing' AND p.prokind = 'f'
UNION ALL
SELECT 'tg:' || c.relname || '.' || t.tgname, pg_catalog.pg_get_triggerdef(t.oid)
  FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = 'sourcing' AND NOT t.tgisinternal
UNION ALL
SELECT 'co:' || c.relname || '.' || k.conname, pg_catalog.pg_get_constraintdef(k.oid)
  FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = 'sourcing'
UNION ALL
SELECT 'ix:' || indexname, indexdef FROM pg_catalog.pg_indexes WHERE schemaname = 'sourcing'
"""


@dataclass(frozen=True)
class Mutation:
    path: str
    old: str
    new: str
    label: str
    sql: bool


def _env() -> dict[str, str]:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env["DATABASE_URL"] = _test_url(env.get("DATABASE_URL") or _dotenv_url())
    return env


def _dotenv_url() -> str:
    for line in (ROOT / ".env").read_text().splitlines():
        if line.startswith("DATABASE_URL="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("DATABASE_URL is not set and not in .env")


def _test_url(url: str) -> str:
    return url.rpartition("/")[0] + "/" + TEST_DB


def _dsn(env: dict[str, str]) -> str:
    return env["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _clear_bytecode() -> None:
    for cache in ROOT.rglob("__pycache__"):
        if ".venv" not in cache.parts:
            shutil.rmtree(cache, ignore_errors=True)


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True)


def _alembic(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return _run(["uv", "run", "alembic", *args], env)


async def _query(env: dict[str, str], sql: str) -> list[tuple]:
    conn = await asyncpg.connect(_dsn(env))
    try:
        return [tuple(r) for r in await conn.fetch(sql)]
    finally:
        await conn.close()


def fingerprint(env: dict[str, str]) -> dict[str, str]:
    rows = asyncio.run(_query(env, FINGERPRINT_SQL))
    return {name: hashlib.sha256(body.encode()).hexdigest() for name, body in rows}


def leftover_rows(env: dict[str, str]) -> dict[str, int]:
    sql = " UNION ALL ".join(f"SELECT '{t}', count(*) FROM sourcing.{t}" for t in PEOPLE_TABLES)
    return {t: n for t, n in asyncio.run(_query(env, sql)) if n}


def drift(expected: dict[str, str], actual: dict[str, str]) -> list[str]:
    names = sorted(set(expected) | set(actual))
    return [n for n in names if expected.get(n) != actual.get(n)]


def diagnostics(env: dict[str, str], expected: dict[str, str] | None) -> dict[str, object]:
    out: dict[str, object] = {"alembic_current": _alembic(env, "current").stdout.strip()}
    try:
        out["leftover_rows"] = leftover_rows(env)
        if expected is not None:
            out["fingerprint_drift"] = drift(expected, fingerprint(env))
        out["locks"] = asyncio.run(
            _query(
                env,
                "SELECT l.locktype, l.mode, l.granted, a.state, a.wait_event_type, "
                "left(a.query, 120) FROM pg_catalog.pg_locks l "
                "JOIN pg_catalog.pg_stat_activity a ON a.pid = l.pid "
                f"WHERE a.datname = '{TEST_DB}' AND a.pid <> pg_backend_pid() "
                "AND l.locktype IN ('advisory', 'relation', 'transactionid')",
            )
        )
    except Exception as exc:  # diagnostics must not hide the original failure
        out["diagnostics_error"] = type(exc).__name__
    out["modified_files"] = _backups()
    return out


def _backups() -> list[str]:
    if not BACKUP_DIR.exists():
        return []
    return sorted(p.name for p in BACKUP_DIR.iterdir())


def recover() -> None:
    manifest = BACKUP_DIR / "manifest.json"
    if not manifest.exists():
        print("nothing to recover")
        return
    entry = json.loads(manifest.read_text())
    target = ROOT / entry["path"]
    target.write_bytes((BACKUP_DIR / "original").read_bytes())
    assert _sha(target) == entry["sha256"], "recovered file does not match its backup"
    shutil.rmtree(BACKUP_DIR)
    print(f"restored {entry['path']}; rebuild the test database before the next run")


def tests() -> list[str]:
    files = sorted((ROOT / "tests").glob("test_people_*.py"))
    extra = ("test_first_party_people.py", "test_service_auth.py", "test_caller_quota.py")
    return [str(p) for p in files] + [str(ROOT / "tests" / name) for name in extra]


def pytest_run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run(["uv", "run", "pytest", "-q", "-x", "-p", "no:cacheprovider", *tests()], env)


def remigrate(env: dict[str, str]) -> bool:
    for args in (("downgrade", PRE_PEOPLE_REVISION), ("upgrade", "head")):
        if _alembic(env, *args).returncode:
            return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mutations", nargs="?", type=Path)
    parser.add_argument(
        "--diagnostics",
        type=Path,
        default=Path(tempfile.gettempdir()) / "people-mutation-diagnostics.txt",
    )
    parser.add_argument("--recover", action="store_true", help="restore a killed run's backup")
    args = parser.parse_args()
    if args.recover:
        recover()
        return 0
    if args.mutations is None:
        parser.error("a mutations file is required")
    if BACKUP_DIR.exists():
        raise SystemExit(f"{BACKUP_DIR} exists: a previous run was killed; run --recover first")
    mutations = [Mutation(*m) for m in runpy.run_path(str(args.mutations))["MUTATIONS"]]
    env = _env()

    def fail(reason: str, output: str, expected: dict[str, str] | None) -> int:
        report = {"reason": reason, **diagnostics(env, expected)}
        args.diagnostics.write_text(json.dumps(report, indent=2, default=str) + "\n\n" + output)
        print(f"STOP: {reason}; diagnostics in {args.diagnostics}")
        return 2

    _clear_bytecode()
    if _alembic(env, "upgrade", "head").returncode:
        return fail("upgrade head failed", "", None)
    if leftover_rows(env):
        return fail("people tables not empty before the baseline", "", None)
    # Rebuild from the migrations so the reference fingerprint cannot inherit
    # a body an earlier, interrupted run replaced in place.
    current = fingerprint(env)
    if not remigrate(env):
        return fail("could not rebuild the people schema", "", None)
    expected = fingerprint(env)
    if changed := drift(expected, current):
        print(f"repaired schema drift left by an earlier run: {changed}", flush=True)
    base = pytest_run(env)
    if base.returncode != 0:
        return fail("baseline not green", base.stdout + base.stderr, expected)
    if leftover_rows(env):
        return fail("the baseline left people rows behind", "", expected)
    print("baseline green", flush=True)

    survivors: list[str] = []
    for m in mutations:
        path = ROOT / m.path
        source = path.read_bytes()
        digest = _sha(path)
        text = source.decode()
        if text.count(m.old) != 1:
            print(f"NOT APPLIED {m.label} ({text.count(m.old)} matches)")
            survivors.append(f"{m.label} [not applied]")
            continue
        BACKUP_DIR.mkdir()
        (BACKUP_DIR / "original").write_bytes(source)
        (BACKUP_DIR / "manifest.json").write_text(json.dumps({"path": m.path, "sha256": digest}))
        output = ""
        try:
            path.write_text(text.replace(m.old, m.new))
            _clear_bytecode()
            if m.sql and not remigrate(env):
                killed = True  # the mutated migration does not even apply
            else:
                run = pytest_run(env)
                killed, output = run.returncode != 0, run.stdout + run.stderr
        finally:
            path.write_bytes(source)
            _clear_bytecode()
            restored = _sha(path) == digest
            if restored:
                shutil.rmtree(BACKUP_DIR)
        if not restored:
            return fail(f"{m.path} not restored after {m.label}", output, expected)
        if m.sql and not remigrate(env):
            return fail(f"could not rebuild the schema after {m.label}", output, expected)
        if (changed := drift(expected, fingerprint(env))) or leftover_rows(env):
            return fail(f"state leaked after {m.label}: {changed}", output, expected)
        print(("KILLED  " if killed else "SURVIVED"), m.label, flush=True)
        if not killed:
            survivors.append(m.label)
    print("survivors:", survivors)
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
