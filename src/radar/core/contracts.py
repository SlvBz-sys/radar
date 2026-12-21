"""Public contracts for modules and handlers (jobs, schedules, collection, vault, errors).

Modules import from ``radar.core.contracts`` and ``radar.core.testing`` only.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from pydantic import BaseModel

from radar.core.clock import Clock
from radar.core.config import Settings
from radar.core.db import Database
from radar.core.errors import (
    ConflictError,
    JobCancelled,
    PermanentJobError,
    RetryableJobError,
    RetryLaterJobError,
    TemplateError,
    VaultPathError,
)

__all__ = [
    "CORE_API_VERSION",
    "Artifact",
    "Clock",
    "ConflictError",
    "FetchResult",
    "FetchState",
    "HandlerSpec",
    "HttpClient",
    "HttpResponse",
    "JobCancelled",
    "JobContext",
    "Module",
    "PermanentJobError",
    "RawEntry",
    "RetryLaterJobError",
    "RetryableJobError",
    "ScheduleSpec",
    "SourceAdapter",
    "SourceRef",
    "TemplateError",
    "Vault",
    "VaultPathError",
]

CORE_API_VERSION = 1

TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
SCHEDULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
GROUP_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

ModelType = type[BaseModel]


class JobContext(Protocol):
    """Runtime context passed to job handlers."""

    job_id: int
    config: Settings
    clock: Clock
    db: Database
    http: HttpClient
    vault: Vault
    log: logging.Logger

    def set_progress(self, percent: int | None = None, message: str | None = None) -> None: ...

    def check_cancelled(self) -> None: ...


@dataclass(frozen=True, slots=True)
class Artifact:
    path: str
    owner: str
    kind: Literal["note", "machine"]
    template: str
    content_hash: str
    size_bytes: int


class Vault(Protocol):
    def create_note(
        self,
        *,
        owner: str,
        path: str,
        template: str,
        context: Mapping[str, Any],
        frontmatter: Mapping[str, Any],
    ) -> Artifact: ...

    def write_machine_file(
        self,
        *,
        owner: str,
        path: str,
        template: str,
        context: Mapping[str, Any],
        frontmatter: Mapping[str, Any] | None = None,
    ) -> Artifact: ...


class HttpResponse(Protocol):
    @property
    def status(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def content(self) -> bytes: ...

    @property
    def final_url(self) -> str: ...


class HttpClient(Protocol):
    async def get(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class SourceRef:
    id: str
    endpoint: str
    options: Mapping[str, Any]


@dataclass(slots=True)
class FetchState:
    """Per-source fetch state.

    ``etag``, ``last_modified`` and ``cursor`` are persisted in the sources table.
    ``known_external_ids`` is a transient runtime hint supplied by the fetch handler
    (never persisted) so adapters can stop paginating early.
    """

    etag: str | None = None
    last_modified: str | None = None
    cursor: dict[str, Any] = field(default_factory=dict)
    known_external_ids: frozenset[str] = field(default_factory=frozenset)


@dataclass(slots=True)
class RawEntry:
    external_id: str
    url: str | None
    title: str | None
    summary: str | None
    author: str | None
    published_at: datetime | None
    payload: dict[str, Any]


@dataclass(slots=True)
class FetchResult:
    not_modified: bool
    entries: list[RawEntry]
    state: FetchState


class SourceAdapter(Protocol):
    name: str

    async def fetch(
        self,
        source: SourceRef,
        state: FetchState,
        http: HttpClient,
    ) -> FetchResult: ...


@dataclass(frozen=True, slots=True)
class HandlerSpec:
    """Registration record for one job type."""

    type: str
    payload_model: ModelType
    run: Callable[[JobContext, Any], Awaitable[None]]
    concurrency_group: str = "default"
    priority: int = 0
    timeout_seconds: int = 300
    max_attempts: int = 3
    backoff_base_seconds: float = 30.0
    backoff_max_seconds: float = 3600.0

    def __post_init__(self) -> None:
        if TYPE_RE.fullmatch(self.type) is None:
            raise ValueError(f"Invalid handler type: {self.type!r}")
        if not (isinstance(self.payload_model, type) and issubclass(self.payload_model, BaseModel)):
            raise ValueError(f"Handler {self.type!r} payload_model must be a BaseModel subclass")
        if GROUP_RE.fullmatch(self.concurrency_group) is None:
            raise ValueError(f"Invalid concurrency group: {self.concurrency_group!r}")
        if self.timeout_seconds < 1:
            raise ValueError("timeout_seconds must be >= 1")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.backoff_base_seconds < 0 or self.backoff_max_seconds < 0:
            raise ValueError("backoff values must be non-negative")


@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    """Default schedule definition contributed by core or a module."""

    id: str
    job_type: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    kind: Literal["interval", "cron"] = "cron"
    interval_seconds: int | None = None
    cron: str | None = None
    timezone: str = "Europe/Moscow"
    misfire_policy: Literal["coalesce", "skip"] = "coalesce"
    grace_seconds: int = 300
    enabled: bool = True

    def __post_init__(self) -> None:
        if SCHEDULE_ID_RE.fullmatch(self.id) is None:
            raise ValueError(f"Invalid schedule id: {self.id!r}")
        if TYPE_RE.fullmatch(self.job_type) is None:
            raise ValueError(f"Invalid schedule job_type: {self.job_type!r}")
        if not isinstance(self.payload, Mapping):
            raise ValueError("schedule payload must be a mapping")
        try:
            json.dumps(dict(self.payload), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"schedule payload is not JSON-serializable: {exc}") from exc
        object.__setattr__(self, "payload", dict(self.payload))

        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown schedule timezone: {self.timezone!r}") from exc

        if self.kind == "interval":
            if self.interval_seconds is None or self.interval_seconds < 60:
                raise ValueError("interval schedules require interval_seconds >= 60")
            if self.cron is not None:
                raise ValueError("interval schedules must not define cron")
        elif self.kind == "cron":
            if self.cron is None or self.interval_seconds is not None:
                raise ValueError("cron schedules require cron and no interval_seconds")
            if not croniter.is_valid(self.cron):
                raise ValueError(f"Invalid cron expression: {self.cron!r}")
        else:
            raise ValueError(f"Invalid schedule kind: {self.kind!r}")

        if self.grace_seconds < 0:
            raise ValueError("grace_seconds must be non-negative")
        if self.misfire_policy not in ("coalesce", "skip"):
            raise ValueError(f"Invalid misfire_policy: {self.misfire_policy!r}")


MODULE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


@dataclass(frozen=True, slots=True)
class Module:
    """A loaded Radar module: its migrations, handlers, schedules and templates.

    Module packages live under ``radar.modules.<name>`` and expose
    ``build(config: Mapping[str, Any]) -> Module``. Core never imports them directly.
    """

    name: str
    api_version: int = CORE_API_VERSION
    migrations_dir: Path | None = None
    handlers: tuple[HandlerSpec, ...] = ()
    schedules: tuple[ScheduleSpec, ...] = ()
    templates_dir: Path | None = None

    def __post_init__(self) -> None:
        if MODULE_NAME_RE.fullmatch(self.name) is None:
            raise ValueError(f"Invalid module name: {self.name!r}")
        if self.name == "core":
            raise ValueError("Module name 'core' is reserved")
        if self.api_version < 1:
            raise ValueError("api_version must be >= 1")
