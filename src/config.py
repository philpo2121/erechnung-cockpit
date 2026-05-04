"""Application configuration loaded from .env via pydantic-settings."""

from __future__ import annotations

import warnings
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings, loaded from environment / .env file.

    All filesystem paths are validated for existence with a warning (not an error)
    so the app remains usable in CI / test environments where directories may
    not yet exist.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    anthropic_api_key: SecretStr = Field(default=SecretStr(""))
    lexware_api_token: SecretStr = Field(default=SecretStr(""))
    lexware_resource_id: SecretStr = Field(default=SecretStr(""))

    inbox_dir: Path
    validated_dir: Path
    archive_dir: Path
    kosit_validator_jar: Path
    kosit_scenarios_xml: Path
    kosit_resources_dir: Path
    test_data_dir: Path

    log_level: str = "INFO"
    log_format: str = "console"

    vision_model: str = "claude-sonnet-4-6"
    vision_max_pages: int = 3
    vision_image_long_edge_px: int = 1568
    vision_timeout_seconds: int = 60
    usd_eur_rate: float = 0.92

    confidence_review_threshold: float = Field(default=0.7, ge=0.0, le=1.0)

    lexware_api_base_url: str = "https://api.lexware.io/v1"
    lexware_timeout_seconds: int = 30
    lexware_rate_limit_per_sec: float = 2.0

    api_host: str = "127.0.0.1"
    api_port: int = 8000
    api_auth_token: SecretStr = Field(default=SecretStr(""))
    api_key: SecretStr = Field(default=SecretStr(""))
    watcher_api_url: str = "http://127.0.0.1:8000"

    lexware_dry_run: bool = True

    cost_log_path: Path = Path("logs/api_costs.jsonl")

    @field_validator(
        "inbox_dir",
        "validated_dir",
        "archive_dir",
        "kosit_resources_dir",
        "test_data_dir",
    )
    @classmethod
    def _warn_if_dir_missing(cls, value: Path) -> Path:
        """Warn (not fail) when a directory path does not exist on disk."""
        if not value.exists():
            warnings.warn(
                f"Configured directory does not exist: {value}",
                UserWarning,
                stacklevel=2,
            )
        return value

    @field_validator("kosit_validator_jar", "kosit_scenarios_xml")
    @classmethod
    def _warn_if_file_missing(cls, value: Path) -> Path:
        """Warn (not fail) when a configured file does not exist."""
        if not value.exists():
            warnings.warn(
                f"Configured file does not exist: {value}",
                UserWarning,
                stacklevel=2,
            )
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = value.upper()
        if upper not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}, got {value!r}")
        return upper

    @field_validator("log_format")
    @classmethod
    def _validate_log_format(cls, value: str) -> str:
        allowed = {"console", "json"}
        lower = value.lower()
        if lower not in allowed:
            raise ValueError(f"LOG_FORMAT must be one of {sorted(allowed)}, got {value!r}")
        return lower


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings singleton."""
    return Settings()
