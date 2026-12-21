"""Validated configuration for the deep research module."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from radar.core.errors import ConfigError


class DeepConfig(BaseModel):
    """Section ``config.deep`` from config/modules.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    interval_seconds: int = Field(default=60, ge=60, le=3600)
    timezone: str = "Europe/Moscow"
    inbox_file: str = Field(default="inbox.md", min_length=1)
    default_level: str = Field(default="standard", pattern=r"^(express|standard|max)$")
    brief_level: str = Field(default="standard", pattern=r"^(express|standard|max)$")
    web_enabled: bool = False
    max_web_queries: int = Field(default=3, ge=0, le=10)
    max_web_results: int = Field(default=5, ge=1, le=10)
    max_archive_items: int = Field(default=20, ge=1, le=100)
    request_budget_usd: float = Field(default=0.60, ge=0.01, le=10.0)
    max_evidence_chars: int = Field(default=900, ge=100, le=5000)
    max_plan_queries: int = Field(default=5, ge=1, le=10)
    fetch_pages: bool = False
    max_page_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)
    fetch_timeout_seconds: float = Field(default=15.0, ge=1, le=60)
    status_note: bool = True

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {value!r}") from exc
        return value

    @field_validator("inbox_file")
    @classmethod
    def _validate_inbox_file(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/"):
            raise ValueError(f"inbox_file must be a relative vault path: {value!r}")
        return cleaned


def load_deep_config(raw: Mapping[str, Any]) -> DeepConfig:
    try:
        return DeepConfig.model_validate(dict(raw))
    except Exception as exc:
        raise ConfigError(f"Invalid deep config: {exc}") from exc
