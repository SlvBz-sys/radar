"""Validated configuration for the daily Obsidian brief module."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, field_validator

from radar.core.errors import ConfigError

DEFAULT_CONTOUR_BY_WEEKDAY = (
    "homelab",
    "devops",
    "windows-corp",
    "homelab",
    "devops",
    "homelab",
    "devops",
)


class BriefConfig(BaseModel):
    """Section ``config.brief`` from config/modules.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cron: str = "0 7 * * *"
    weekly_cron: str = "0 7 * * 0"
    timezone: str = "Europe/Moscow"
    lookback_hours: int = Field(default=24, ge=1, le=168)
    ai_limit: int = Field(default=3, ge=0, le=20)
    contour_limit: int = Field(default=4, ge=0, le=20)
    weak_signal_limit: int = Field(default=2, ge=0, le=10)
    weak_signal_min_trend: float = Field(default=55.0, ge=0, le=100)
    weak_signal_max_sources: int = Field(default=2, ge=1, le=10)
    patches_limit: int = Field(default=5, ge=0, le=20)
    excerpt_chars: int = Field(default=180, ge=40, le=1000)
    stack_actions_limit: int = Field(default=5, ge=0, le=20)
    stack_plan_limit: int = Field(default=3, ge=0, le=20)
    stack_patches_limit: int = Field(default=5, ge=0, le=20)
    weekly_stories_limit: int = Field(default=5, ge=0, le=20)
    weekly_topics_limit: int = Field(default=5, ge=0, le=20)
    weekly_stack_limit: int = Field(default=5, ge=0, le=20)
    weekly_feedback_limit: int = Field(default=10, ge=0, le=50)
    translate: bool = True
    patch_topics: list[str] = Field(default_factory=lambda: ["patches"])
    contour_by_weekday: list[str] = Field(default_factory=lambda: list(DEFAULT_CONTOUR_BY_WEEKDAY))

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {value!r}") from exc
        return value

    @field_validator("cron", "weekly_cron")
    @classmethod
    def _validate_cron(cls, value: str) -> str:
        expression = value.strip()
        if len(expression.split()) != 5 or not croniter.is_valid(expression):
            raise ValueError(f"brief cron must be a valid 5-field cron expression: {value!r}")
        return expression

    @field_validator("contour_by_weekday")
    @classmethod
    def _validate_rotation(cls, value: list[str]) -> list[str]:
        if len(value) != 7:
            raise ValueError("contour_by_weekday must contain exactly 7 entries (Mon..Sun)")
        if any(not item.strip() for item in value):
            raise ValueError("contour_by_weekday entries must not be empty")
        return [item.strip() for item in value]

    @field_validator("patch_topics")
    @classmethod
    def _validate_patch_topics(cls, value: list[str]) -> list[str]:
        if not value or any(not item.strip() for item in value):
            raise ValueError("patch_topics must be a non-empty list of topic ids")
        return [item.strip() for item in value]


def load_brief_config(raw: Mapping[str, Any]) -> BriefConfig:
    try:
        return BriefConfig.model_validate(dict(raw))
    except Exception as exc:
        raise ConfigError(f"Invalid brief config: {exc}") from exc
