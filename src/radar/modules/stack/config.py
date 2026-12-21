"""Validated configuration for the stack inventory and matching module."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from radar.core.errors import ConfigError

DEFAULT_STACK_FILES = (
    "_stack-homelab.md",
    "_stack-devops.md",
    "_stack-windows.md",
    "_stack-ai.md",
)


class StackConfig(BaseModel):
    """Section ``config.stack`` from config/modules.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    interval_seconds: int = Field(default=1800, ge=60, le=86400)
    timezone: str = "Europe/Moscow"
    lookback_hours: int = Field(default=168, ge=1, le=720)
    eol_enabled: bool = True
    eol_api_base: str = "https://endoflife.date/api"
    eol_page_base: str = "https://endoflife.date"
    eol_warning_days: int = Field(default=90, ge=0, le=3650)
    max_alerts_per_item: int = Field(default=8, ge=1, le=100)
    stack_files: list[str] = Field(default_factory=lambda: list(DEFAULT_STACK_FILES))
    status_note: bool = True

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {value!r}") from exc
        return value

    @field_validator("eol_api_base", "eol_page_base")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        parts = urlsplit(normalized)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"Expected http(s) URL, got {value!r}")
        return normalized

    @field_validator("stack_files")
    @classmethod
    def _validate_files(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("stack_files must not be empty")
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            item = raw.strip()
            if not item or not item.endswith(".md"):
                raise ValueError(f"stack file must be a Markdown file name: {raw!r}")
            path = PurePosixPath(item)
            if path.is_absolute() or ".." in path.parts or len(path.parts) != 1:
                raise ValueError(f"stack file must be a vault-level file name: {raw!r}")
            if item in seen:
                raise ValueError(f"Duplicate stack file: {item!r}")
            seen.add(item)
            cleaned.append(item)
        return cleaned


def load_stack_config(raw: Mapping[str, Any]) -> StackConfig:
    try:
        return StackConfig.model_validate(dict(raw))
    except Exception as exc:
        raise ConfigError(f"Invalid stack config: {exc}") from exc
