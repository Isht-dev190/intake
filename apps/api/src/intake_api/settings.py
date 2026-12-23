"""Validated configuration from INTAKE_* environment variables."""

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INTAKE_", extra="ignore")

    # Local default: the `api` role on the Compose Postgres, trust auth (compose.yaml, ADR 0017).
    database_url: str = "postgresql+psycopg://api@127.0.0.1:5432/intake"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    ready_timeout_s: float = Field(default=2.0, gt=0, le=30)

    @field_validator("database_url")
    @classmethod
    def _async_psycopg_only(cls, value: str) -> str:
        if not value.startswith("postgresql+psycopg://"):
            raise ValueError("database_url must use the postgresql+psycopg:// driver")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
