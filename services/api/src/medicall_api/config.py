"""Application configuration for the MediCall AI backend API."""

import json
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Typed runtime settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "MediCall AI API"
    app_version: str = "0.2.0"
    app_env: Literal["development", "test", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)

    database_url: str = "sqlite+aiosqlite:///./data/medicall.db"
    sqlite_busy_timeout_ms: int = Field(default=5000, ge=500, le=60000)
    sqlite_lock_retries: int = Field(default=3, ge=0, le=10)

    internal_service_token: str = "dev-internal-token-change-me"
    admin_api_token: str = ""
    require_internal_auth_on_worker_routes: bool = False
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://127.0.0.1:5173", "http://localhost:5173"]
    )

    clinic_timezone: str = "Asia/Kolkata"
    min_booking_lead_minutes: int = Field(default=15, ge=0, le=1440)
    idempotency_ttl_hours: int = Field(default=24, ge=1, le=720)

    ws_max_queue_size: int = Field(default=100, ge=5, le=2000)
    ws_heartbeat_interval_secs: float = Field(default=20.0, ge=1.0, le=300.0)
    ws_send_timeout_secs: float = Field(default=2.0, ge=0.1, le=30.0)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: str | list[str]) -> list[str]:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return [str(origin).strip() for origin in parsed if str(origin).strip()]
            return [origin.strip() for origin in stripped.split(",") if origin.strip()]
        return value

    def is_sqlite(self) -> bool:
        """Return True when configured against a SQLite database backend."""
        return self.database_url.startswith("sqlite")

    def is_internal_auth_configured(self) -> bool:
        """Return True only when a non-placeholder internal token is configured safely."""
        token = self.internal_service_token.strip()
        if not token:
            return False
        placeholder = "change_me_to_a_long_random_secret_in_dev_and_prod"
        if token == placeholder or token.startswith("replace-with-"):
            return False
        return not (
            self.app_env in {"staging", "production"} and token == "dev-internal-token-change-me"
        )

    def is_admin_auth_configured(self) -> bool:
        """Return True when an explicit non-placeholder admin operator token is configured."""
        token = self.admin_api_token.strip()
        if not token:
            return False
        if token.startswith("change_me_") or token.startswith("replace-with-"):
            return False
        return not (
            self.app_env in {"staging", "production"} and token == "dev-admin-token-change-me"
        )

    def health_config_flags(self) -> dict[str, bool | str]:
        """Return non-secret configuration diagnostics for health/readiness checks."""
        return {
            "app_env": self.app_env,
            "database_backend": "sqlite" if self.is_sqlite() else "other",
            "internal_token_configured": self.is_internal_auth_configured(),
            "admin_token_configured": self.is_admin_auth_configured(),
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance for dependency injection."""
    return Settings()
