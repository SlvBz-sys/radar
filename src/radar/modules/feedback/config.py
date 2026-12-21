"""Validated configuration for the feedback module."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from radar.core.errors import ConfigError


class FeedbackConfig(BaseModel):
    """Section ``config.feedback`` from config/modules.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    interval_seconds: int = Field(default=900, ge=60, le=86400)
    timezone: str = "Europe/Moscow"
    up_weight: float = Field(default=0.10, ge=0.0, le=1.0)
    follow_weight: float = Field(default=0.05, ge=0.0, le=1.0)
    noise_weight: float = Field(default=0.15, ge=0.0, le=1.0)
    min_weight: float = Field(default=0.5, gt=0.0, le=1.0)
    max_weight: float = Field(default=1.5, ge=1.0, le=3.0)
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
    def _validate_bounds(self) -> FeedbackConfig:
        if self.min_weight > self.max_weight:
            raise ValueError("min_weight must be <= max_weight")
        return self


def load_feedback_config(raw: Mapping[str, Any]) -> FeedbackConfig:
    try:
        return FeedbackConfig.model_validate(dict(raw))
    except Exception as exc:
        raise ConfigError(f"Invalid feedback config: {exc}") from exc
