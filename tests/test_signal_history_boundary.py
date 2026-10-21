"""The history guard as a privilege boundary. A role with ordinary DML
grants - what the application should connect as in production - must not be
able to delete or rewrite signal history by any route: not by a session
variable (there is no such bypass), not by replica mode (superuser-only),
not by disabling the trigger (owner-only).

Needs a superuser to create the probe role; the local and CI test role is
one. Skipped otherwise rather than silently passing."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.signal_db_helpers import batch, claim, fresh_domain, item, observed, purge
from tests.test_signal_concurrency import Harness

PROBE_PASSWORD = "probe-password"


@pytest.fixture
async def probe(test_database_url):
    """A login role with DML on the sourcing schema, nothing more."""
    admin = create_async_engine(test_database_url)
    role = f"signal_probe_{uuid.uuid4().hex[:8]}"
    async with admin.connect() as connection:
        if not await connection.scalar(
            text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        ):
            await admin.dispose()
            pytest.skip("creating the probe role needs a superuser test connection")
        await connection.execute(
            text(f"CREATE ROLE {role} LOGIN PASSWORD '{PROBE_PASSWORD}' NOSUPERUSER NOCREATEROLE")
        )
        await connection.execute(text(f"GRANT USAGE ON SCHEMA sourcing TO {role}"))
        await connection.execute(
            text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA sourcing TO {role}")
        )
        await connection.commit()
    scheme_and_creds, _, host_and_db = test_database_url.partition("@")
    scheme = scheme_and_creds.split("://")[0]
    engine = create_async_engine(f"{scheme}://{role}:{PROBE_PASSWORD}@{host_and_db}")
    try:
        yield engine
    finally:
        await engine.dispose()
        async with admin.connect() as connection:
            await connection.execute(text(f"DROP OWNED BY {role}"))
            await connection.execute(text(f"DROP ROLE {role}"))
            await connection.commit()
        await admin.dispose()


@pytest.fixture
async def seeded(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = Harness(engine)
    domain = harness.domain()
    page = item(domain)
    await harness.apply(
        await harness.lease(domain), batch(domain, observed(page, claim(page, domain)))
    )
    try:
        yield domain
    finally:
        await harness.cleanup()
        await engine.dispose()


async def _attempt(engine, *statements: str, domain: str) -> None:
    async with engine.connect() as connection:
        for statement in statements:
            await connection.execute(text(statement), {"d": domain})
        await connection.commit()


DELETE_EVIDENCE = (
    "DELETE FROM sourcing.signal_evidence WHERE signal_id IN "
    "(SELECT id FROM sourcing.company_signals WHERE domain = :d)"
)


async def test_a_session_variable_cannot_unlock_history(probe, seeded):
    with pytest.raises(DBAPIError, match="cannot be deleted"):
        await _attempt(
            probe,
            "SET LOCAL sourcing.allow_history_purge = 'on'",  # the removed bypass
            DELETE_EVIDENCE,
            domain=seeded,
        )


async def test_replica_mode_is_out_of_reach(probe, seeded):
    with pytest.raises(DBAPIError, match="permission denied"):
        await _attempt(probe, "SET LOCAL session_replication_role = replica", domain=seeded)


async def test_the_trigger_cannot_be_disabled(probe, seeded):
    with pytest.raises(DBAPIError, match="must be owner"):
        await _attempt(
            probe,
            "ALTER TABLE sourcing.signal_evidence DISABLE TRIGGER signal_evidence_history_guard",
            domain=seeded,
        )


async def test_history_cannot_be_rewritten_either(probe, seeded):
    with pytest.raises(DBAPIError, match="immutable"):
        await _attempt(
            probe,
            "UPDATE sourcing.signal_evidence SET matched_rule = 'forged' WHERE signal_id IN "
            "(SELECT id FROM sourcing.company_signals WHERE domain = :d)",
            domain=seeded,
        )


async def test_the_privileged_path_still_works_for_retention(test_database_url):
    engine = create_async_engine(test_database_url)
    domain = fresh_domain()
    harness = Harness(engine)
    harness.domains.append(domain)
    page = item(domain)
    try:
        await harness.apply(
            await harness.lease(domain), batch(domain, observed(page, claim(page, domain)))
        )
        async with engine.connect() as connection:
            await purge(connection, domain)
            await connection.commit()
        assert (await harness.counts(domain))["evidence"] == 0
    finally:
        await engine.dispose()
