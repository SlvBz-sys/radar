"""Validated configuration for the deterministic processing module."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from radar.core.errors import ConfigError


class ProcessingConfig(BaseModel):
    """Section ``config.processing`` from config/modules.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    interval_seconds: int = Field(default=900, ge=60, le=86400)
    timezone: str = "Europe/Moscow"
    batch_size: int = Field(default=200, ge=1, le=1000)
    story_window_hours: int = Field(default=72, ge=1, le=336)
    duplicate_threshold: float = Field(default=0.70, ge=0.5, le=1.0)
    story_threshold: float = Field(default=0.40, ge=0.2, le=1.0)
    max_text_chars: int = Field(default=20000, ge=200, le=100000)
    trend_baseline_days: int = Field(default=7, ge=1, le=30)
    score_half_life_hours: float = Field(default=24.0, ge=1.0, le=336.0)
    status_note: bool = True

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _validate_thresholds(self) -> ProcessingConfig:
        if self.story_threshold > self.duplicate_threshold:
            raise ValueError("story_threshold must be <= duplicate_threshold")
        return self


def load_processing_config(raw: Mapping[str, Any]) -> ProcessingConfig:
    try:
        return ProcessingConfig.model_validate(dict(raw))
    except Exception as exc:
        raise ConfigError(f"Invalid processing config: {exc}") from exc
