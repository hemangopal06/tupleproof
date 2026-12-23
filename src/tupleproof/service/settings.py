"""Configuration, all from environment variables starting with ``TUPLEPROOF_``."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TUPLEPROOF_", env_file=".env", extra="ignore")

    #: Where checks and results are stored. SQLite suits one machine; use PostgreSQL to scale out.
    database_url: str = "sqlite:///tupleproof.sqlite3"
    #: Scratch servers for confirming counterexamples, as URLs. Never point them at real data.
    replay_postgres: SecretStr | None = None
    replay_mysql: SecretStr | None = None

    #: Checks run at the same time in this process. 0 turns this instance into an API-only node.
    workers: int = Field(default=2, ge=0, le=64)
    #: Memory for one worker. A typical check uses about 150 MB; one that needs more than this is stopped.
    worker_memory_mb: int = Field(default=1024, ge=256)
    default_seconds: float = Field(default=10, gt=0)
    max_seconds: float = Field(default=30, gt=0)
    max_rows: int = Field(default=6, ge=1, le=10)

    #: SHA-256 hashes of accepted API keys, comma separated. Empty means no key is needed.
    api_key_hashes: str = ""
    requests_per_minute: int = Field(default=30, ge=1)
    max_queued: int = Field(default=200, ge=1)
    max_body_bytes: int = Field(default=256_000, ge=1_000)
    keep_days: int = Field(default=30, ge=1)
    #: Event streams one caller may hold open, and connections one API process accepts in all.
    streams_per_client: int = Field(default=20, ge=1)
    max_connections: int = Field(default=1_000, ge=10)
    #: The header in which a proxy in front of this service puts the caller's address, such as X-Real-IP.
    #: It must be one that the proxy overwrites, or callers can write their own. Empty: use the connection.
    client_ip_header: str = ""

    cors_origins: str = ""
    web_dir: Path | None = None
    log_level: str = "INFO"

    @property
    def replay_urls(self) -> list[str]:
        return [u.get_secret_value() for u in (self.replay_postgres, self.replay_mysql) if u is not None]

    @property
    def key_hashes(self) -> frozenset[str]:
        return frozenset(h.strip().lower() for h in self.api_key_hashes.split(",") if h.strip())

    @property
    def origins(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
