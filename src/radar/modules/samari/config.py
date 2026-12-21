"""Validated configuration for the samari learning module."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, field_validator

from radar.core.errors import ConfigError


class SamariConfig(BaseModel):
    """Section ``config.samari`` from config/modules.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    timezone: str = "Europe/Moscow"
    lesson_cron: str = "30 8 * * 1-5"
    lab_cron: str = "0 10 * * 6"
    review_cron: str = "0 10 * * 0"
    scan_interval_seconds: int = Field(default=900, ge=60, le=86400)
    lessons_dir: str = Field(default="samari", min_length=1)
    web_search_enabled: bool = True
    max_search_queries: int = Field(default=1, ge=0, le=3)
    max_sources: int = Field(default=5, ge=0, le=10)
    max_archive_items: int = Field(default=3, ge=0, le=20)
    request_budget_usd: float = Field(default=0.25, ge=0.01, le=10.0)
    status_note: bool = True

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {value!r}") from exc
        return value

    @field_validator("lesson_cron", "lab_cron", "review_cron")
    @classmethod
    def _validate_cron(cls, value: str) -> str:
        if not croniter.is_valid(value):
            raise ValueError(f"Invalid cron expression: {value!r}")
        return value

    @field_validator("lessons_dir")
    @classmethod
    def _validate_lessons_dir(cls, value: str) -> str:
        cleaned = value.strip().strip("/")
        if not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/"):
            raise ValueError(f"lessons_dir must be a relative vault directory: {value!r}")
        return cleaned


def load_samari_config(raw: Mapping[str, Any]) -> SamariConfig:
    try:
        return SamariConfig.model_validate(dict(raw))
    except Exception as exc:
        raise ConfigError(f"Invalid samari config: {exc}") from exc
