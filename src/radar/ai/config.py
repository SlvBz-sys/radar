"""AI layer configuration (models, pricing, budgets, API key env lookup)."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from radar.core.errors import ConfigError

API_KEY_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")


class AiConfig(BaseModel):
    """Runtime config for optional LLM calls; the secret itself is read from env."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    enabled: bool = True
    base_url: str = "https://opencode.ai/inference/go/openai/v1"
    api_key_env: str = "OPENCODE_API_KEY"
    fast_model: str = Field(default="deepseek-v4.1-flash", min_length=1)
    strong_model: str = Field(default="deepseek-v4-pro", min_length=1)
    user_agent: str = Field(default="Radar/0.1.0", min_length=1)
    session_header: str | None = "x-opencode-session"
    console_api_base: str = "https://opencode.ai/console/api"
    web_search_provider: Literal["opencode", "searxng"] = "opencode"
    searxng_base_url: str = "http://searxng:8080"
    web_search_price_usd: float = Field(default=0.01, ge=0)
    fast_input_price_per_million: float = Field(default=0.30, ge=0)
    fast_output_price_per_million: float = Field(default=1.20, ge=0)
    strong_input_price_per_million: float = Field(default=1.32, ge=0)
    strong_output_price_per_million: float = Field(default=3.96, ge=0)
    monthly_budget_usd: float = Field(default=10.0, ge=0)
    daily_budget_usd: float = Field(default=1.0, ge=0)
    timeout_seconds: float = Field(default=180.0, ge=1, le=300)
    max_output_tokens: int = Field(default=8000, ge=64, le=32000)

    @field_validator("base_url", "console_api_base", "searxng_base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        parts = urlsplit(normalized)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"Expected http(s) base_url, got {value!r}")
        return normalized

    @field_validator("api_key_env")
    @classmethod
    def _validate_api_key_env(cls, value: str) -> str:
        if API_KEY_ENV_RE.fullmatch(value) is None:
            raise ValueError(f"Invalid environment variable name: {value!r}")
        return value

    @field_validator("session_header")
    @classmethod
    def _validate_session_header(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if HEADER_NAME_RE.fullmatch(cleaned) is None:
            raise ValueError(f"Invalid HTTP header name: {value!r}")
        return cleaned

    @field_validator("user_agent")
    @classmethod
    def _validate_user_agent(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("user_agent must not be empty")
        return cleaned

    def api_key(self) -> str | None:
        value = os.environ.get(self.api_key_env, "").strip()
        return value or None

    def model_for(self, mode: Literal["fast", "strong"] = "fast") -> str:
        return self.strong_model if mode == "strong" else self.fast_model

    def prices_for(self, mode: Literal["fast", "strong"] = "fast") -> tuple[float, float]:
        if mode == "strong":
            return (
                self.strong_input_price_per_million,
                self.strong_output_price_per_million,
            )
        return (
            self.fast_input_price_per_million,
            self.fast_output_price_per_million,
        )


def load_ai_config(path: Path | None = None) -> AiConfig:
    """Load config/ai.yaml; a missing file means defaults (key still read from env)."""
    config_path = path
    if config_path is None:
        env_path = os.environ.get("RADAR_AI_CONFIG", "").strip()
        config_path = Path(env_path) if env_path else Path("config/ai.yaml")
    if not config_path.is_file():
        if config_path.exists():
            raise ConfigError(f"AI config is not a file: {config_path}")
        return AiConfig()
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot read AI config {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"AI config {config_path} must be a mapping")
    try:
        return AiConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid AI config {config_path}: {exc}") from exc
