from __future__ import annotations

import pytest

from app.core.settings import Settings


def test_defaults_to_development_with_no_database_url():
    settings = Settings(_env_file=None)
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
