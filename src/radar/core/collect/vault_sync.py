"""Vault-driven sources sync: read ``Radar/_sources.md`` and apply it safely."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from radar.core.collect.config import SourceConfig, SourcesFile
from radar.core.collect.sync import SyncReport, apply_sources_snapshot
from radar.core.collect.vault_sources import load_sources_note
from radar.core.config import Settings
from radar.core.constants import SOURCES_SYNC_STATE_KEY
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.sources import SourceRow, SourcesRepo
from radar.core.timeutil import now_utc

REMOVAL_GRACE_SCANS = 2


@dataclass(frozen=True, slots=True)
class PendingRemoval:
    id: str
    count: int


@dataclass(frozen=True, slots=True)
class VaultSyncOutcome:
    report: SyncReport | None
    error: str | None
    pending_removals: tuple[PendingRemoval, ...] = ()


def _normalize_state(value: object) -> dict[str, Any]:
    state: dict[str, Any] = {"missing_counts": {}, "last_error": None}
    if not isinstance(value, dict):
        return state
    counts = value.get("missing_counts")
    if isinstance(counts, dict):
        clean: dict[str, int] = {}
        for key, count in counts.items():
            if isinstance(key, str) and isinstance(count, int) and count > 0:
                clean[key] = count
        state["missing_counts"] = clean
    last_error = value.get("last_error")
    if isinstance(last_error, str):
        state["last_error"] = last_error
    return state


def _save_state_if_changed(
    db: Database,
    old_state: dict[str, Any],
    new_state: dict[str, Any],
    *,
    now: datetime,
) -> None:
    if new_state != old_state:
        KvRepo(db).set_json(SOURCES_SYNC_STATE_KEY, new_state, now=now)


def _pending_removals(missing_counts: dict[str, int]) -> tuple[PendingRemoval, ...]:
    return tuple(
        PendingRemoval(id=source_id, count=count)
        for source_id, count in sorted(missing_counts.items())
    )


def _duration_from_seconds(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{seconds // 60}m"


def _source_config_from_row(row: SourceRow) -> SourceConfig:
    data: dict[str, Any] = {
        "id": row.id,
        "title": row.title,
        "adapter": row.adapter,
        "endpoint": row.endpoint,
        "poll_interval": _duration_from_seconds(row.poll_interval_seconds),
        "tags": list(row.tags),
        "enabled": row.enabled,
    }
    if row.options:
        data["options"] = row.options
    parsed = SourcesFile.model_validate({"version": 1, "sources": [data]})
    return parsed.sources[0]


def sync_vault_sources(
    settings: Settings,
    db: Database,
    *,
    now: datetime | None = None,
) -> VaultSyncOutcome:
    """Read the vault sources note and apply it; never fail on user note errors.

    Removed sources are disabled only after two consecutive valid scans without them, so a
    temporarily missing or half-synced file cannot silently disable collection. Parse and
    validation errors leave the active database configuration untouched.
    """
    now_dt = now if now is not None else now_utc()
    path = settings.resolved_sources_note
    previous_state = _normalize_state(KvRepo(db).get_json(SOURCES_SYNC_STATE_KEY))
    previous_missing: dict[str, int] = previous_state["missing_counts"]

    try:
        parsed = load_sources_note(path)
    except ConfigError as exc:
        error = str(exc)
        new_state: dict[str, Any] = {"missing_counts": previous_missing, "last_error": error}
        _save_state_if_changed(db, previous_state, new_state, now=now_dt)
        return VaultSyncOutcome(
            report=None,
            error=error,
            pending_removals=_pending_removals(previous_missing),
        )

    existing = {row.id: row for row in SourcesRepo(db).list()}
    configured_ids = {source.id for source in parsed.sources}

    new_missing: dict[str, int] = {}
    for source_id, row in sorted(existing.items()):
        if source_id in configured_ids or not row.enabled:
            continue
        count = previous_missing.get(source_id, 0) + 1
        if count < REMOVAL_GRACE_SCANS:
            new_missing[source_id] = count

    effective_sources: list[SourceConfig] = list(parsed.sources)
    for source_id in sorted(new_missing):
        effective_sources.append(_source_config_from_row(existing[source_id]))
    effective = SourcesFile(version=parsed.version, sources=effective_sources)

    report = apply_sources_snapshot(settings, db, effective, now=now_dt)
    success_state: dict[str, Any] = {"missing_counts": new_missing, "last_error": None}
    _save_state_if_changed(db, previous_state, success_state, now=now_dt)
    return VaultSyncOutcome(
        report=report,
        error=None,
        pending_removals=_pending_removals(new_missing),
    )


def sources_sync_state(db: Database) -> dict[str, Any]:
    """Expose normalized sync state for tests and diagnostics."""
    return _normalize_state(KvRepo(db).get_json(SOURCES_SYNC_STATE_KEY))
