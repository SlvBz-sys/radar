"""Typed records for stack inventory, raw candidates and alerts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class StackItem:
    item_key: str
    contour: str
    name: str
    version: str | None
    track: tuple[str, ...]
    aliases: tuple[str, ...]
    eol_product: str | None
    source_file: str


@dataclass(frozen=True, slots=True)
class RawCandidate:
    id: int
    source_id: str
    adapter: str
    tags: tuple[str, ...]
    title: str
    summary: str
    url: str | None
    effective_at: datetime
    published_at: datetime | None


@dataclass(frozen=True, slots=True)
class StackAlert:
    item_key: str
    contour: str
    kind: str
    severity: str
    title: str
    url: str | None
    reason: str
    installed_version: str | None
    candidate_version: str | None
    raw_item_id: int | None
    published_at: datetime | None


@dataclass(frozen=True, slots=True)
class EolAlert:
    item_key: str
    kind: str
    severity: str
    title: str
    url: str | None
    reason: str
    installed_version: str | None
    candidate_version: str | None


@dataclass(frozen=True, slots=True)
class StackAlertRow:
    id: int
    item_key: str
    item_name: str
    item_version: str | None
    contour: str
    kind: str
    severity: str
    title: str
    url: str | None
    reason: str
    installed_version: str | None
    candidate_version: str | None
    raw_item_id: int | None
    published_at: datetime | None


@dataclass(frozen=True, slots=True)
class StackSummary:
    inventory_count: int
    severity_counts: dict[str, int]
    kind_counts: dict[str, int]
    inventory: tuple[StackItem, ...]
    alerts: tuple[StackAlertRow, ...]
