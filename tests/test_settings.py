from __future__ import annotations

import pytest

from app.core.settings import Settings


def test_defaults_to_development_with_no_database_url():
    # database_url passed explicitly rather than left to the environment:
    # CI sets a real DATABASE_URL for the rest of the suite, and
    # _env_file=None only skips the .env file, not process env vars.
    settings = Settings(_env_file=None, database_url="")
    assert settings.env == "development"
    assert settings.database_url == ""


def test_non_development_env_requires_database_url():
    with pytest.raises(ValueError, match="DATABASE_URL"):
        Settings(_env_file=None, env="production", database_url="")


def test_non_development_env_accepts_database_url():
    settings = Settings(
        _env_file=None,
        env="production",
        database_url="postgresql+asyncpg://user:pass@host/db",
    )
    assert settings.env == "production"


def test_job_ingestion_is_off_by_default():
    assert Settings(_env_file=None, database_url="").job_ingestion_enabled is False


def test_job_ingestion_can_be_enabled_per_environment():
    settings = Settings(_env_file=None, database_url="", job_ingestion_enabled=True)
    assert settings.job_ingestion_enabled is True
