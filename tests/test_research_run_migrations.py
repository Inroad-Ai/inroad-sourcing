"""Migrations 4961580509a4 (caller ownership) and 411a57ffb859 (claim
fencing), run against a scratch database this module creates and drops: the
upgrade from rows written by earlier code, the downgrade's refusal to lose or
merge data, a round trip, and no drift between the models and the migrations."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from app.core.settings import settings
from app.db import research_run as research_run_db
from app.models.base import Base

SCRATCH_DB = "inroad_sourcing_p4_migration_scratch"
BEFORE = "796520d6c692"
OWNERSHIP = "4961580509a4"
FENCING = "411a57ffb859"
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def _url(dbname: str, *, asyncpg_dsn: bool = False) -> str:
    base, _, _ = settings.database_url.rpartition("/")
    url = f"{base}/{dbname}"
    return url.replace("postgresql+asyncpg://", "postgresql://") if asyncpg_dsn else url


async def _drop_and_create() -> None:
    admin = await asyncpg.connect(_url("postgres", asyncpg_dsn=True))
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{SCRATCH_DB}"')
    finally:
        await admin.close()


async def _drop() -> None:
    admin = await asyncpg.connect(_url("postgres", asyncpg_dsn=True))
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)')
    finally:
        await admin.close()


def _alembic(action: str, revision: str) -> None:
    config = Config(str(ALEMBIC_INI))
    config.attributes["configure_url"] = _url(SCRATCH_DB)
    getattr(command, action)(config, revision)


async def _sql(statement: str, **params: Any) -> list[Any]:
    engine = create_async_engine(_url(SCRATCH_DB))
    try:
        async with engine.begin() as connection:
            result = await connection.execute(text(statement), params)
            return list(result) if result.returns_rows else []
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def scratch():
    assert SCRATCH_DB.startswith("inroad_sourcing_p4_")  # never anything shared
    asyncio.run(_drop_and_create())
    _alembic("upgrade", BEFORE)
    ids = {name: uuid.uuid4() for name in ("pending", "running", "completed", "failed")}
    for status, run_id in ids.items():
        asyncio.run(
            _sql(
                "INSERT INTO sourcing.research_runs (id, request_id, domain, status, started_at) "
                "VALUES (:id, :request_id, 'legacy.example.com', :status, "
                "CASE WHEN :status = 'pending' THEN NULL ELSE now() END)",
                id=run_id,
                request_id=f"legacy-{status}",
                status=status,
            )
        )
    try:
        yield ids
    finally:
        asyncio.run(_drop())


def test_upgrade_assigns_every_existing_run_to_inroad_api_and_keeps_its_id(scratch):
    _alembic("upgrade", OWNERSHIP)

    rows = asyncio.run(
        _sql("SELECT id, caller_service, request_id, status FROM sourcing.research_runs")
    )
    assert {row.id for row in rows} == set(scratch.values())
    assert {row.caller_service for row in rows} == {"inroad-api"}
    assert {row.status for row in rows} == {"pending", "running", "completed", "failed"}


def test_request_ids_are_unique_per_caller_after_the_upgrade(scratch):
    asyncio.run(
        _sql(
            "INSERT INTO sourcing.research_runs (caller_service, request_id, domain) "
            "VALUES ('inroad-intelligence', 'legacy-pending', 'other.example.com')"
        )
    )
    with pytest.raises(Exception, match="research_runs_caller_request_id_key"):
        asyncio.run(
            _sql(
                "INSERT INTO sourcing.research_runs (caller_service, request_id, domain) "
                "VALUES ('inroad-api', 'legacy-pending', 'x.example.com')"
            )
        )
    with pytest.raises(Exception, match="research_runs_caller_service_check"):
        asyncio.run(
            _sql(
                "INSERT INTO sourcing.research_runs (caller_service, request_id, domain) "
                "VALUES ('IntroLee API', 'bad-caller', 'x.example.com')"
            )
        )


def test_fencing_upgrade_makes_a_legacy_running_run_recoverable(scratch):
    _alembic("upgrade", FENCING)

    rows = {
        row.status: row
        for row in asyncio.run(
            _sql(
                "SELECT status, attempt, claim_expires_at <= clock_timestamp() AS expired, "
                "claim_expires_at IS NULL AS no_lease FROM sourcing.research_runs "
                "WHERE caller_service = 'inroad-api'"
            )
        )
    }
    assert all(row.attempt == 0 for row in rows.values())
    assert rows["running"].expired is True
    assert rows["pending"].no_lease and rows["completed"].no_lease and rows["failed"].no_lease

    async def claim_legacy_running() -> Any:
        engine = create_async_engine(_url(SCRATCH_DB))
        try:
            async with AsyncSession(engine, expire_on_commit=False) as db:
                return await research_run_db.claim_run(
                    db, run_id=scratch["running"], ttl=timedelta(minutes=2), max_attempts=3
                )
        finally:
            await engine.dispose()

    claim = asyncio.run(claim_legacy_running())
    assert claim is not None and claim.attempt == 1


def test_the_models_match_the_migrated_schema(scratch):
    async def diff() -> list[Any]:
        engine = create_async_engine(_url(SCRATCH_DB))
        try:
            async with engine.connect() as connection:

                def compare(sync_connection: Any) -> list[Any]:
                    context = MigrationContext.configure(
                        sync_connection,
                        opts={
                            "include_schemas": True,
                            "include_name": lambda name, type_, parent: (
                                name == "sourcing" if type_ == "schema" else True
                            ),
                            "version_table_schema": "sourcing",
                        },
                    )
                    return list(compare_metadata(context, Base.metadata))

                return await connection.run_sync(compare)
        finally:
            await engine.dispose()

    # The models describe head; later tests in this module expect FENCING again.
    _alembic("upgrade", "head")
    try:
        assert asyncio.run(diff()) == []
    finally:
        _alembic("downgrade", FENCING)


def test_downgrade_refuses_while_two_callers_share_a_request_id(scratch):
    with pytest.raises(Exception, match="more than one caller"):
        _alembic("downgrade", BEFORE)

    # One transaction: the fencing downgrade that ran first was rolled back too.
    version = asyncio.run(_sql("SELECT version_num FROM sourcing.alembic_version"))
    assert [row.version_num for row in version] == [FENCING]
    count = asyncio.run(_sql("SELECT count(*) AS n FROM sourcing.research_runs"))
    assert count[0].n == 5


def test_downgrade_and_upgrade_round_trip_once_the_conflict_is_resolved(scratch):
    asyncio.run(
        _sql("DELETE FROM sourcing.research_runs WHERE caller_service = 'inroad-intelligence'")
    )
    _alembic("downgrade", BEFORE)
    columns = {
        row.column_name
        for row in asyncio.run(
            _sql(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'sourcing' AND table_name = 'research_runs'"
            )
        )
    }
    assert not {"caller_service", "attempt", "claim_expires_at"} & columns
    assert {row.id for row in asyncio.run(_sql("SELECT id FROM sourcing.research_runs"))} == set(
        scratch.values()
    )

    _alembic("upgrade", FENCING)
    version = asyncio.run(_sql("SELECT version_num FROM sourcing.alembic_version"))
    assert [row.version_num for row in version] == [FENCING]
