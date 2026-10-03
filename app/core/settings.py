"""pydantic-settings config. Nothing else reads os.environ directly."""

from __future__ import annotations

from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=_ENV_FILE, extra="ignore")

    # development | staging | production
    env: str = "development"
    # DEBUG | INFO | WARNING | ERROR
    log_level: str = "INFO"

    database_url: str = ""
    redis_url: str = "redis://localhost:6379"

    @model_validator(mode="after")
    def _require_database_url_outside_development(self) -> Settings:
        if self.env != "development" and not self.database_url:
            raise ValueError("DATABASE_URL is required when ENV is not 'development'")
        return self


settings = Settings()
