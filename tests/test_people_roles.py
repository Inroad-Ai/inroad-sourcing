"""Role separation for people data (D16, gate P2), demonstrated end to end.

A scratch database is created and migrated by a NON-superuser owner role.
The grants in app/db/people_privileges.py - the statements a deployment
runs - are applied to separate runtime, retention and operator roles, plus
a role with no grants and one deliberately mis-granted DELETE. Each role
then does what it may and is refused what it may not.

Needs a superuser test connection to create roles and the database;
skipped otherwise rather than silently passing."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from app.core.settings import settings
from app.db import people_lease as lease_db
from app.db import people_run as run_db
from app.db.people_errors import PeopleDbErrorCode
from app.db.people_ingest import apply_people_batch
from app.db.people_privacy import (
    ErasureIdentifier,
    PeopleErasureError,
    erase,
    purge,
    register_erasure,
)
from app.db.people_privileges import (
    PEOPLE_TABLES,
    operator_grants,
    retention_grants,
    runtime_grants,
)
from app.domain.people_attestation import AttemptIdentity, open_attempt_attestor
from tests.people_db_helpers import (
    FP,
    LEASE,
    OK_REPORT,
    RING,
    Card,
    attest_as_provider,
    build_batch,
    fresh_domain,
)
from tests.test_signal_migration import _alembic

pytestmark = pytest.mark.asyncio

PASSWORD = "probe-password"
SUFFIX = uuid.uuid4().hex[:8]
DB = f"inroad_people_roles_{SUFFIX}"
ROLES = {
    name: f"people_{name}_{SUFFIX}"
    for name in ("owner", "runtime", "retention", "operator", "nobody", "misgrant")
}


def _base() -> tuple[str, str]:
    scheme_and_creds, _, host_and_db = settings.database_url.partition("@")
    scheme = scheme_and_creds.split("://")[0]
    host = host_and_db.rsplit("/", 1)[0]
    return scheme, host


def url_for(role: str, database: str = DB) -> str:
    scheme, host = _base()
    return f"{scheme}://{role}:{PASSWORD}@{host}/{database}"


def _admin_dsn(database: str) -> str:
    base, _, _ = settings.database_url.rpartition("/")
    return f"{base}/{database}".replace("postgresql+asyncpg://", "postgresql://")


async def _setup() -> bool:
    admin = await asyncpg.connect(_admin_dsn("postgres"))
    try:
        if not await admin.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            return False
        for role in ROLES.values():
            await admin.execute(
                f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}' "
                "NOSUPERUSER NOCREATEROLE NOCREATEDB NOINHERIT"
            )
        await admin.execute(f'CREATE DATABASE "{DB}" OWNER {ROLES["owner"]}')
        await admin.execute(f'REVOKE ALL ON DATABASE "{DB}" FROM PUBLIC')
        for role in ROLES.values():
            await admin.execute(f'GRANT CONNECT ON DATABASE "{DB}" TO {role}')
    finally:
        await admin.close()
    return True


async def _grant() -> None:
    owner = await asyncpg.connect(
        url_for(ROLES["owner"]).replace("postgresql+asyncpg://", "postgresql://")
    )
    try:
        statements = (
            runtime_grants(ROLES["runtime"])
            + retention_grants(ROLES["retention"])
            + operator_grants(ROLES["operator"])
            + runtime_grants(ROLES["misgrant"])
            + [
                f"GRANT DELETE ON {', '.join('sourcing.' + t for t in PEOPLE_TABLES)} "
                f"TO {ROLES['misgrant']}",
                f"GRANT USAGE ON SCHEMA sourcing TO {ROLES['nobody']}",
            ]
        )
        for statement in statements:
            await owner.execute(statement)
    finally:
        await owner.close()


async def _teardown() -> None:
    admin = await asyncpg.connect(_admin_dsn("postgres"))
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{DB}" WITH (FORCE)')
        for role in ROLES.values():
            await admin.execute(f"DROP ROLE IF EXISTS {role}")
    finally:
        await admin.close()


@pytest.fixture(scope="module")
def roles_db():
    if not asyncio.run(_setup()):
        asyncio.run(_teardown())
        pytest.skip("creating roles needs a superuser test connection")
    try:
        command.upgrade(_alembic(url_for(ROLES["owner"])), "head")
        asyncio.run(_grant())
        yield
    finally:
        asyncio.run(_teardown())


async def _as(role: str, *statements: str, **params) -> None:
    engine = create_async_engine(url_for(ROLES[role]))
    try:
        async with engine.connect() as connection:
            for statement in statements:
                await connection.execute(text(statement), params)
            await connection.commit()
    finally:
        await engine.dispose()


async def _refused(role: str, statement: str, sqlstate: str = "42501", **params) -> None:
    with pytest.raises(DBAPIError) as refused:
        await _as(role, statement, **params)
    assert refused.value.orig.sqlstate == sqlstate, str(refused.value.orig)


async def _ingest_as_runtime(domain: str) -> None:
    engine = create_async_engine(url_for(ROLES["runtime"]))
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            run, _ = await run_db.create_or_get_existing(
                db, request_id=str(uuid.uuid4()), domain=domain
            )
            claim = await run_db.claim_run(db, run_id=run.id, ttl=timedelta(minutes=10))
            assert claim is not None
            acquired = await lease_db.acquire_lease(
                db,
                domain=domain,
                provider=FP,
                run_id=run.id,
                duration=LEASE,
                run_attempt=claim.attempt,
            )
            await db.commit()
            assert acquired.lease is not None
            attestor = open_attempt_attestor(
                AttemptIdentity(run.id, claim.attempt, acquired.lease.epoch)
            )
            # The runtime role verifies the attempt (SELECT ... FOR SHARE on
            # people_runs) and records the qualifying observation (D21).
            applied = await apply_people_batch(
                db,
                lease=acquired.lease,
                batch=attest_as_provider(
                    attestor,
                    build_batch(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))]),
                ),
                report=OK_REPORT,
                keyring=RING,
                attestor=attestor,
                release_lease=True,
            )
            assert applied.page_observations_recorded == 1
            await db.commit()
    finally:
        await engine.dispose()


async def test_the_owner_is_not_a_superuser(roles_db):
    engine = create_async_engine(url_for(ROLES["owner"]))
    try:
        async with engine.connect() as connection:
            assert not await connection.scalar(
                text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
            )
            owner = await connection.scalar(
                text("SELECT tableowner FROM pg_tables WHERE tablename = 'persons'")
            )
            assert owner == ROLES["owner"]
    finally:
        await engine.dispose()


async def test_runtime_can_ingest_but_never_delete_or_bypass(roles_db):
    domain = fresh_domain()
    await _ingest_as_runtime(domain)
    for statement in (
        "DELETE FROM sourcing.persons",
        "DELETE FROM sourcing.people_evidence",
        "TRUNCATE sourcing.persons CASCADE",
        "INSERT INTO sourcing.people_suppressions (kind, domain, origin, erasure_request_id) "
        "VALUES ('domain', 'x.test', 'opt_out', gen_random_uuid())",
        "SELECT sourcing.people_erase_register(gen_random_uuid(), 'T-1')",
        "SELECT * FROM sourcing.people_purge(10)",
        "SELECT * FROM sourcing.people_erase_preview(ARRAY['email'], ARRAY[NULL], ARRAY['a@b.c'])",
        "SET session_replication_role = replica",
    ):
        await _refused("runtime", statement)
    await _refused("runtime", "ALTER TABLE sourcing.persons DISABLE TRIGGER persons_row_guard")


async def test_a_misgranted_delete_is_still_refused_by_the_guard(roles_db):
    domain = fresh_domain()
    await _ingest_as_runtime(domain)
    await _refused(
        "misgrant",
        "DELETE FROM sourcing.people_evidence WHERE revision_id IN (SELECT rv.id FROM "
        "sourcing.people_page_revisions rv JOIN sourcing.people_pages pg ON pg.id = rv.page_id "
        "WHERE pg.domain = :d)",
        sqlstate="55000",
        d=domain,
    )


async def test_retention_role_can_only_purge(roles_db):
    engine = create_async_engine(url_for(ROLES["retention"]))
    try:
        async with AsyncSession(engine) as db:
            result = await purge(db, limit=10)
            await db.commit()
        assert result.total >= 0
    finally:
        await engine.dispose()
    for statement in (
        "SELECT count(*) FROM sourcing.persons",
        "DELETE FROM sourcing.persons",
        "SELECT sourcing.people_erase_register(gen_random_uuid(), 'T-1')",
    ):
        await _refused("retention", statement)


async def test_operator_can_erase_and_is_recorded_but_cannot_purge_or_read_people(roles_db):
    domain = fresh_domain()
    await _ingest_as_runtime(domain)
    request = uuid.uuid4()
    engine = create_async_engine(url_for(ROLES["operator"]))
    try:
        async with AsyncSession(engine) as db:
            await register_erasure(db, request_id=request, request_ref="T-OPS-1")
            result = await erase(
                db,
                request_id=request,
                identifiers=[ErasureIdentifier.email(f"jane@{domain}")],
                keyring=RING,
            )
            await db.commit()
            assert result.persons_deleted == 1 and result.suppressions_added == 2
            executed_by = await db.scalar(
                text("SELECT executed_by FROM sourcing.people_erasure_requests WHERE id = :r"),
                {"r": request},
            )
            assert executed_by == ROLES["operator"]
            with pytest.raises(PeopleErasureError) as refused:
                await purge(db, limit=10)
            assert refused.value.code is PeopleDbErrorCode.PERMISSION_DENIED
    finally:
        await engine.dispose()
    for statement in ("SELECT count(*) FROM sourcing.persons", "DELETE FROM sourcing.persons"):
        await _refused("operator", statement)


async def test_a_role_without_grants_can_execute_nothing(roles_db):
    for statement in (
        "SELECT * FROM sourcing.people_purge(10)",
        "SELECT * FROM sourcing.people_retention_overdue()",
        "SELECT sourcing.people_erase_register(gen_random_uuid(), 'T-1')",
        "SELECT * FROM sourcing.people_erase_preview(ARRAY['email'], ARRAY[NULL], ARRAY['a@b.c'])",
        "SELECT count(*) FROM sourcing.people_suppressions",
    ):
        await _refused("nobody", statement)


async def test_runtime_records_observations_but_can_never_change_or_remove_them(roles_db):
    domain = fresh_domain()
    await _ingest_as_runtime(domain)
    engine = create_async_engine(url_for(ROLES["runtime"]))
    try:
        async with engine.connect() as connection:
            count = await connection.scalar(
                text("SELECT count(*) FROM sourcing.people_page_observations")
            )
        assert count >= 1
    finally:
        await engine.dispose()
    for statement in (
        "UPDATE sourcing.people_page_observations SET extractor_version = 'forged'",
        "DELETE FROM sourcing.people_page_observations",
        "TRUNCATE sourcing.people_page_observations",
    ):
        await _refused("runtime", statement)
    # Even a mistaken DELETE grant is stopped by the row guard.
    await _refused("misgrant", "DELETE FROM sourcing.people_page_observations", sqlstate="55000")
