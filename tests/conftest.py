"""Shared fixtures. DATABASE_URL has to be set (see .env.example / CI env)
because app.core.database builds a SQLAlchemy engine at import time.

Real Postgres fixtures for the research_runs tests: a dedicated test
database, migrated by the same Alembic revisions that build the dev
database, and each test runs inside a transaction that's rolled back
afterward so nothing persists. Same shape as inroad-api's conftest."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from app.core.settings import settings as pg_settings

# Overridable so a phase that adds migrations can test them against a
# dedicated database instead of upgrading the shared test database.
_TEST_DB_NAME = os.environ.get("SOURCING_TEST_DB_NAME", "inroad_sourcing_test")
_ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.fixture(autouse=True)
def _llm_provider_is_anthropic(monkeypatch):
    """Tests patch the provider they expect; a local LLM_PROVIDER=gemini must
    not make one build a real client instead. Tests that select Gemini do
    so explicitly."""
    monkeypatch.setattr(pg_settings, "llm_provider", "anthropic")
    # Likewise a local GEMINI_THINKING_* setting.
    monkeypatch.setattr(pg_settings, "gemini_thinking_level", None)
    monkeypatch.setattr(pg_settings, "gemini_thinking_budget", None)
    # And never a live Olostep: a local OLOSTEP_COLLECTION_ENABLED=true plus a
    # real key would otherwise give every research-job test a billable client.
    monkeypatch.setattr(pg_settings, "olostep_collection_enabled", False)
    monkeypatch.setattr(pg_settings, "olostep_api_key", SecretStr(""))
    # The same for every key of the shared web pool (app/net/web_access.py).
    monkeypatch.setattr(pg_settings, "olostep_api_keys", SecretStr(""))
    monkeypatch.setattr(pg_settings, "firecrawl_api_keys", SecretStr(""))
    monkeypatch.setattr(pg_settings, "tavily_api_keys", SecretStr(""))
    monkeypatch.setattr(pg_settings, "tinyfish_api_keys", SecretStr(""))
    monkeypatch.setattr(pg_settings, "keenable_api_keys", SecretStr(""))
    monkeypatch.setattr(pg_settings, "web_fallback_on_no_result", False)
    # Every paid provider, whatever the developer's .env holds: a test that
    # needs one builds it with a fake client or sets a fake key itself.
    monkeypatch.setattr(pg_settings, "gemini_api_key", "")
    monkeypatch.setattr(pg_settings, "anthropic_api_key", "")
    monkeypatch.setattr(pg_settings, "groq_api_key", SecretStr(""))
    monkeypatch.setattr(pg_settings, "modelscope_api_key", SecretStr(""))
    monkeypatch.setattr(pg_settings, "openai_api_key", SecretStr(""))
    monkeypatch.setattr(pg_settings, "uk_companies_house_api_key", SecretStr(""))
    monkeypatch.setattr(pg_settings, "github_token", SecretStr(""))
    # Every collector flag at its default (off), as in CI: a test that needs
    # one on sets it itself. A local .env must not change what tests see.
    for flag in (
        "company_discovery_enabled",
        "company_discovery_open_web_enabled",
        # DuckDB opens its own connections, past the socket guard below.
        "customer_search_places_enabled",
        "runtime_search_enabled",
        "job_ingestion_enabled",
        "job_index_refresh_enabled",
        "ats_refresh_enabled",
        "job_description_retention_enabled",
        "signal_collection_enabled",
        "signal_provider_first_party_enabled",
        "signal_provider_gdelt_enabled",
        "signal_discovery_fallback_enabled",
        "hn_intake_enabled",
        "uk_sponsor_register_enabled",
        "sec_edgar_intake_enabled",
        "ireland_cro_intake_enabled",
        "singapore_acra_intake_enabled",
        "canada_corporations_intake_enabled",
        "bluesky_intake_enabled",
        "uk_companies_house_intake_enabled",
        "nl_ind_register_enabled",
        "github_org_intake_enabled",
        "sbir_intake_enabled",
        "yc_intake_enabled",
        "betalist_intake_enabled",
        "people_collection_enabled",
        "people_provider_first_party_enabled",
        "people_read_enabled",
        "opportunity_index_enabled",
    ):
        monkeypatch.setattr(pg_settings, flag, False)


_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", None})


def _is_ip_literal(name: str) -> bool:
    # Resolving a literal involves no DNS (the SSRF tests rely on it).
    import ipaddress

    try:
        ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        return False
    return True


@pytest.fixture(autouse=True)
def _no_outbound_network(monkeypatch):
    """The backstop under the pins above: no test resolves a public host.
    Every real provider call starts with a DNS lookup, so a forgotten mock
    fails here instead of reaching (and billing) the provider. Loopback stays
    reachable for the test Postgres and Redis."""
    import socket

    real = socket.getaddrinfo

    def guarded(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in _LOOPBACK and not _is_ip_literal(name):
            raise OSError(f"tests may not resolve {name!r}: mock the provider")
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded)

    # An IP literal skips DNS, so connections are checked too.
    import ipaddress

    def _check_address(address):
        if isinstance(address, tuple) and address:
            ip = ipaddress.ip_address(str(address[0]).split("%")[0])
            if not ip.is_loopback:
                raise OSError(f"tests may not connect to {address[0]!r}: mock the provider")

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_connect(self, address):
        _check_address(address)
        return real_connect(self, address)

    def guarded_connect_ex(self, address):
        _check_address(address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)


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
