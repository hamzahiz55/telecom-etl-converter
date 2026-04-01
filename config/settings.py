"""Centralized configuration using Pydantic Settings.

Configuration is loaded from environment variables with optional .env file support.
All settings have sensible defaults for development while requiring explicit
configuration for production deployments.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """PostgreSQL database connection settings."""

    model_config = SettingsConfigDict(env_prefix="DB_", extra="ignore")

    host: str = "localhost"
    port: int = 5433
    user: str = "postgres"
    password: str = "1234"
    name: str = Field(default="conv", alias="DB_NAME")
    schema_name: str = Field(default="tables", alias="DB_SCHEMA")
    ssl_mode: str = Field(default="prefer", alias="DB_SSL_MODE")
    pool_size: int = 10
    pool_overflow: int = 20
    connect_timeout: int = 10

    @property
    def dsn(self) -> str:
        """Generate PostgreSQL connection string."""
        return (
            f"postgresql://{self.user}:{self.password}@{self.host}:{self.port}/{self.name}"
            f"?sslmode={self.ssl_mode}"
        )

    @property
    def dsn_safe(self) -> str:
        """DSN with password masked for logging."""
        return (
            f"postgresql://{self.user}:***@{self.host}:{self.port}/{self.name}"
            f"?sslmode={self.ssl_mode}"
        )


class ProcessingSettings(BaseSettings):
    """ETL processing configuration."""

    model_config = SettingsConfigDict(env_prefix="ETL_", extra="ignore")

    batch_size: int = 5000
    parallel_workers: int = 4
    staging_dir: Path = Path("staging")
    durability: Literal["low", "standard", "high"] = "standard"
    encoding: str = "utf-8"
    fallback_encoding: str = "latin-1"

    @field_validator("batch_size")
    @classmethod
    def validate_batch_size(cls, v: int) -> int:
        if v < 100:
            raise ValueError("batch_size must be at least 100")
        if v > 50000:
            raise ValueError("batch_size should not exceed 50000")
        return v

    @field_validator("parallel_workers")
    @classmethod
    def validate_workers(cls, v: int) -> int:
        if v < 1:
            raise ValueError("parallel_workers must be at least 1")
        if v > 32:
            raise ValueError("parallel_workers should not exceed 32")
        return v


class CollectorSettings(BaseSettings):
    """Remote file collection settings."""

    model_config = SettingsConfigDict(env_prefix="COLLECTOR_", extra="ignore")

    poll_interval: int = 300
    state_file: Path = Path("collect_state.db")
    config_file: Path = Path("sources.yaml")
    ssh_timeout: int = 30
    download_chunk_size: int = 262144  # 256KB
    max_concurrent_downloads: int = 4
    retry_attempts: int = 3
    retry_delay: int = 5

    @field_validator("poll_interval")
    @classmethod
    def validate_poll_interval(cls, v: int) -> int:
        if v < 10:
            raise ValueError("poll_interval must be at least 10 seconds")
        return v


class LoggingSettings(BaseSettings):
    """Logging configuration."""

    model_config = SettingsConfigDict(env_prefix="LOG_", extra="ignore")

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    format: Literal["json", "console", "plain"] = "json"
    file: Optional[Path] = None
    max_bytes: int = 10_485_760  # 10MB
    backup_count: int = 5
    include_timestamp: bool = True
    include_caller: bool = True


class MetricsSettings(BaseSettings):
    """Prometheus metrics configuration."""

    model_config = SettingsConfigDict(env_prefix="METRICS_", extra="ignore")

    enabled: bool = True
    port: int = 9090
    host: str = "0.0.0.0"
    path: str = "/metrics"


class SchemaSettings(BaseSettings):
    """Schema file locations."""

    model_config = SettingsConfigDict(env_prefix="SCHEMA_", extra="ignore")

    asn1_dir: Path = Path("schemas/asn1")
    csv_dir: Path = Path("schemas/csv")
    csv_catalog: Path = Path("ascii_schemas.json")
    auto_generate: bool = True


class Settings(BaseSettings):
    """Main application settings aggregating all sub-configurations."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_nested_delimiter="__",
    )

    # Application metadata
    app_name: str = "telecom-etl"
    app_version: str = "1.0.0"
    environment: Literal["development", "staging", "production"] = "development"
    debug: bool = False

    # Sub-configurations
    db: DatabaseSettings = Field(default_factory=DatabaseSettings)
    processing: ProcessingSettings = Field(default_factory=ProcessingSettings)
    collector: CollectorSettings = Field(default_factory=CollectorSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    metrics: MetricsSettings = Field(default_factory=MetricsSettings)
    schemas: SchemaSettings = Field(default_factory=SchemaSettings)

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def is_development(self) -> bool:
        return self.environment == "development"


@lru_cache
def get_settings() -> Settings:
    """Get cached application settings.

    Uses LRU cache to ensure settings are loaded only once.
    Call `get_settings.cache_clear()` to reload settings.
    """
    return Settings()


def load_settings_from_file(config_path: Path) -> Settings:
    """Load settings from a specific .env file."""
    return Settings(_env_file=config_path)
