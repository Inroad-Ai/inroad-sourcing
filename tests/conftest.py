"""Shared fixtures. DATABASE_URL has to be set (see .env.example / CI env)
because app.core.database builds a SQLAlchemy engine at import time.

Real Postgres fixtures for the research_runs tests: a dedicated test
database, migrated by the same Alembic revisions that build the dev
database, and each test runs inside a transaction that's rolled back
afterward so nothing persists. Same shape as inroad-api's conftest."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from app.core.settings import settings as pg_settings

_TEST_DB_NAME = "inroad_sourcing_test"
_ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def _with_database(url: str, dbname: str) -> str:
    base, _, _ = url.rpartition("/")
    return f"{base}/{dbname}"


def _admin_dsn() -> str:
    # asyncpg wants a plain postgresql:// DSN, not SQLAlchemy's +asyncpg one.
    return _with_database(pg_settings.database_url, "postgres").replace(
        "postgresql+asyncpg://", "postgresql://"
    )


async def _ensure_test_database() -> None:
    conn = await asyncpg.connect(_admin_dsn())
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", _TEST_DB_NAME)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{_TEST_DB_NAME}"')
    finally:
        await conn.close()


def _migrate_test_database(test_db_url: str) -> None:
    config = Config(str(_ALEMBIC_INI))
    config.attributes["configure_url"] = test_db_url
    command.upgrade(config, "head")


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """Session-scoped: the test database is created and migrated once, not
    once per test. Doesn't hand out an engine, just the URL: pytest-asyncio
    gives each test function its own event loop by default, and an asyncpg
    connection pool built on one loop breaks when a later test's loop tries
    to use it, so the engine itself has to be built fresh per test."""
    asyncio.run(_ensure_test_database())
    test_db_url = _with_database(pg_settings.database_url, _TEST_DB_NAME)
    _migrate_test_database(test_db_url)
    return test_db_url


@pytest_asyncio.fixture
async def db_session(test_database_url: str) -> AsyncGenerator[AsyncSession, None]:
    """One real transaction per test, rolled back after, so nothing a test
    writes outlives it."""
    engine = create_async_engine(test_database_url)
    try:
        async with engine.connect() as connection:
            await connection.begin()
            session = AsyncSession(
                bind=connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            try:
                yield session
            finally:
                await session.close()
                await connection.rollback()
    finally:
        await engine.dispose()
