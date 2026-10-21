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

    # LLM provider config - operational, not policy. See
    # app/domain/extraction.py's ExtractionPolicy for the separate,
    # non-env-driven application-policy limits (max_documents, etc).
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-4-5-20251001"
    llm_max_output_tokens: int = 4096
    llm_timeout_seconds: float = 60.0

    # ATS job ingestion (PR #6). Off by default: it adds outbound requests to
    # third-party ATS APIs and writes job tables, so it is enabled per
    # environment once the provider behavior checks in the PR are done.
    job_ingestion_enabled: bool = False

    # Company signals (PR #7). All off: collection needs the global flag AND
    # the provider's flag, and must not be enabled before every gate in
    # docs/signals/DESIGN.md section 15 is met (above all: a DML-only runtime
    # database role). A job queued while enabled does nothing once disabled.
    signal_collection_enabled: bool = False
    signal_provider_first_party_enabled: bool = False
    signal_provider_gdelt_enabled: bool = False

    @model_validator(mode="after")
    def _require_database_url_outside_development(self) -> Settings:
        if self.env != "development" and not self.database_url:
            raise ValueError("DATABASE_URL is required when ENV is not 'development'")
        return self


settings = Settings()
