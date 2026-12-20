"""Validation schema for config/sources.yaml (Core v1 adapters: rss, github_releases)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from radar.core.config import ID_PATTERN
from radar.core.errors import ConfigError

DURATION_RE = re.compile(r"^(\d+)([mhd])$")
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
GITHUB_REPO_PATH_RE = re.compile(r"^/repos/[^/]+/[^/]+/?$")

MIN_POLL_INTERVAL_SECONDS = 300
MAX_POLL_INTERVAL_SECONDS = 7 * 24 * 3600

_DURATION_UNITS = {"m": 60, "h": 3600, "d": 86400}


def parse_duration(value: str) -> int:
    """Parse '30m', '6h', '1d' into seconds with bounds 5 minutes .. 7 days."""
    match = DURATION_RE.fullmatch(value.strip())
    if match is None:
        raise ValueError(f"Invalid duration {value!r}; expected e.g. '30m', '6h', '1d'")
    seconds = int(match.group(1)) * _DURATION_UNITS[match.group(2)]
    if not MIN_POLL_INTERVAL_SECONDS <= seconds <= MAX_POLL_INTERVAL_SECONDS:
        raise ValueError(f"poll_interval must be between 5m and 7d, got {value!r}")
    return seconds


class SourceCommon(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=ID_PATTERN)
    title: str = Field(min_length=1, max_length=200)
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    poll_interval: str = "30m"

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for tag in value:
            if TAG_RE.fullmatch(tag) is None:
                raise ValueError(f"Invalid tag {tag!r}")
            if tag in seen:
                raise ValueError(f"Duplicate tag {tag!r}")
            seen.add(tag)
        return value

    @field_validator("poll_interval")
    @classmethod
    def _validate_poll_interval(cls, value: str) -> str:
        parse_duration(value)
        return value

    @property
    def poll_interval_seconds(self) -> int:
        return parse_duration(self.poll_interval)


class RssOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RssSource(SourceCommon):
    adapter: Literal["rss"]
    endpoint: AnyHttpUrl
    options: RssOptions = Field(default_factory=RssOptions)


class GitHubReleasesOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    include_prereleases: bool = False
    max_pages: int = Field(default=3, ge=1, le=10)
    token_env: str | None = Field(default="GITHUB_TOKEN", pattern=ENV_RE.pattern)


class GitHubReleasesSource(SourceCommon):
    adapter: Literal["github_releases"]
    endpoint: AnyHttpUrl
    options: GitHubReleasesOptions = Field(default_factory=GitHubReleasesOptions)

    @field_validator("endpoint")
    @classmethod
    def _validate_github_endpoint(cls, value: AnyHttpUrl) -> AnyHttpUrl:
        if value.scheme != "https":
            raise ValueError("github_releases endpoint must use https")
        if GITHUB_REPO_PATH_RE.fullmatch(value.path or "") is None:
            raise ValueError("github_releases endpoint must be https://<host>/repos/<owner>/<repo>")
        return value


SourceConfig = Annotated[RssSource | GitHubReleasesSource, Field(discriminator="adapter")]


class SourcesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    sources: list[SourceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> SourcesFile:
        seen: set[str] = set()
        for source in self.sources:
            if source.id in seen:
                raise ValueError(f"Duplicate source id: {source.id!r}")
            seen.add(source.id)
        return self


def source_options(source: SourceConfig) -> dict[str, Any]:
    return source.options.model_dump(mode="json")


def load_sources_file(path: Path) -> SourcesFile:
    """Read and validate config/sources.yaml, converting failures to ConfigError."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read sources config {path}: {exc}") from exc

    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise ConfigError(f"Sources config {path} must be a mapping")

    try:
        return SourcesFile.model_validate(parsed)
    except ValidationError as exc:
        raise ConfigError(f"Invalid sources config {path}: {exc}") from exc
