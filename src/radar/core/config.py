"""Application settings and YAML config loaders."""

from __future__ import annotations

import contextlib
import os
import re
import socket
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from radar.core.errors import ConfigError

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LOG_LEVELS: tuple[LogLevel, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")

ID_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
ID_RE = re.compile(ID_PATTERN)


class ConcurrencySettings(BaseModel):
    """Per-group concurrency limits for the asyncio worker pool."""

    model_config = ConfigDict(extra="forbid")

    fetch: int = Field(default=4, ge=1, le=64)
    cpu: int = Field(default=1, ge=1, le=64)
    llm: int = Field(default=2, ge=1, le=64)
    maintenance: int = Field(default=1, ge=1, le=64)
    default: int = Field(default=2, ge=1, le=64)

    def limits(self) -> dict[str, int]:
        """Return a mapping of concurrency group name to max parallel jobs."""
        return {
            "fetch": self.fetch,
            "cpu": self.cpu,
            "llm": self.llm,
            "maintenance": self.maintenance,
            "default": self.default,
        }


class Settings(BaseSettings):
    """Effective runtime configuration, loaded from environment and optional .env file."""

    model_config = SettingsConfigDict(
        env_prefix="RADAR_",
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
        case_sensitive=False,
        frozen=True,
    )

    sources_file: Path = Path("config/sources.yaml")
    sources_note: Path = Path("_sources.md")
    sources_sync_seconds: int = Field(default=60, ge=60, le=3600)
    modules_file: Path = Path("config/modules.yaml")

    data_dir: Path = Path("/data")
    db_path: Path | None = None
    vault_root: Path = Path("/vault")
    migrations_dir: Path = Path("migrations")
    timezone: str = "Europe/Moscow"
    log_level: LogLevel = "INFO"

    http_timeout_seconds: float = Field(default=20.0, ge=1, le=120)
    http_connect_timeout_seconds: float = Field(default=5.0, ge=1, le=60)
    http_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024)
    http_max_redirects: int = Field(default=5, ge=0, le=10)
    http_per_host_concurrency: int = Field(default=2, ge=1, le=16)
    http_global_concurrency: int = Field(default=8, ge=1, le=64)

    scheduler_tick_seconds: float = Field(default=15.0, ge=1, le=300)
    job_retention_days: int = Field(default=90, ge=0)
    worker_id: str = Field(
        default_factory=socket.gethostname,
        min_length=1,
        max_length=128,
    )

    backup_dir: Path | None = None
    backup_keep: int = Field(default=7, ge=1, le=365)

    concurrency: ConcurrencySettings = Field(default_factory=ConcurrencySettings)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {value!r}") from exc
        return value

    @property
    def resolved_db_path(self) -> Path:
        return self.db_path if self.db_path is not None else self.data_dir / "radar.db"

    @property
    def resolved_backup_dir(self) -> Path:
        return self.backup_dir if self.backup_dir is not None else self.data_dir / "backups"

    @property
    def resolved_sources_note(self) -> Path:
        if self.sources_note.is_absolute():
            return self.sources_note
        return self.vault_root / self.sources_note

    def ensure_data_dirs(self) -> None:
        """Create runtime data and backup directories with owner-only permissions."""
        for directory in (
            self.data_dir,
            self.resolved_db_path.parent,
            self.resolved_backup_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(directory, 0o700)


class ModulesFile(BaseModel):
    """Shape of config/modules.yaml (module config values are validated by each module)."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    enabled: list[str] = Field(default_factory=list)
    config: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("enabled")
    @classmethod
    def _validate_enabled(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for name in value:
            if ID_RE.fullmatch(name) is None:
                raise ValueError(f"Invalid module name: {name!r}")
            if name == "core":
                raise ValueError("Module name 'core' is reserved")
            if name in seen:
                raise ValueError(f"Duplicate module name: {name!r}")
            seen.add(name)
        return value


def load_modules_file(path: Path) -> ModulesFile:
    """Read and validate config/modules.yaml, converting failures to ConfigError."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read modules config {path}: {exc}") from exc

    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise ConfigError(f"Modules config {path} must be a mapping")

    try:
        return ModulesFile.model_validate(parsed)
    except ValidationError as exc:
        raise ConfigError(f"Invalid modules config {path}: {exc}") from exc
