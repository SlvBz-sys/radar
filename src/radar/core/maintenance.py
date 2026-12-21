"""Maintenance jobs: database backup, integrity check, status note and job pruning."""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, ConfigDict

from radar.core.collect.sync import SyncReport
from radar.core.collect.vault_sync import REMOVAL_GRACE_SCANS, VaultSyncOutcome, sync_vault_sources
from radar.core.config import Settings
from radar.core.constants import (
    BACKUP_LAST_KEY,
    HEARTBEAT_KEY,
    INTEGRITY_LAST_KEY,
    PRUNE_LAST_KEY,
    SOURCES_STATUS_SIGNATURE_KEY,
)
from radar.core.contracts import HandlerSpec, JobContext, ScheduleSpec
from radar.core.db import Database, open_connection
from radar.core.errors import BackupError, DatabaseError, PermanentJobError, RetryableJobError
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.repositories.sources import SourcesRepo
from radar.core.timeutil import format_utc

BACKUP_SPACE_MARGIN_BYTES = 5 * 1024 * 1024
STATUS_NOTE_PATH = "_machine/_status.md"
SOURCES_STATUS_NOTE_PATH = "_machine/sources.md"


@dataclass(frozen=True, slots=True)
class BackupResult:
    path: Path
    size_bytes: int
    removed: tuple[Path, ...]


@dataclass(frozen=True, slots=True)
class IntegrityResult:
    ok: bool
    detail: str


def _verify_backup(path: Path) -> str:
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(path)
        rows = conn.execute("PRAGMA quick_check").fetchall()
        if not rows:
            return "no result"
        return "; ".join(str(row[0]) for row in rows)
    except sqlite3.Error as exc:
        return f"error: {exc}"
    finally:
        if conn is not None:
            conn.close()


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def backup_database(
    settings: Settings,
    db: Database,
    *,
    now: datetime,
    keep: int | None = None,
) -> BackupResult:
    """Create a verified VACUUM INTO backup, then retain the newest ``keep`` copies."""
    if not db.path.is_file():
        raise BackupError(f"Database file not found: {db.path}")

    backup_dir = settings.resolved_backup_dir
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            backup_dir.chmod(0o700)
    except OSError as exc:
        raise BackupError(f"Cannot create backup directory {backup_dir}: {exc}") from exc

    db_size = db.path.stat().st_size
    try:
        usage = shutil.disk_usage(backup_dir)
    except OSError as exc:
        raise BackupError(f"Cannot read free space for {backup_dir}: {exc}") from exc
    required = db_size + BACKUP_SPACE_MARGIN_BYTES
    if usage.free < required:
        raise BackupError(
            f"Insufficient free space in {backup_dir}: need {required} bytes, "
            f"available {usage.free} bytes"
        )

    stamp = now.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"radar-{stamp}.db"
    counter = 1
    while target.exists():
        target = backup_dir / f"radar-{stamp}-{counter}.db"
        counter += 1

    conn: sqlite3.Connection | None = None
    try:
        conn = open_connection(db.path)
        conn.execute(f"VACUUM INTO {_sql_string(str(target))}")
    except (sqlite3.Error, OSError, DatabaseError) as exc:
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)
        raise BackupError(f"VACUUM INTO failed for {db.path}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()

    with contextlib.suppress(OSError):
        target.chmod(0o600)

    verification = _verify_backup(target)
    if verification != "ok":
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)
        raise BackupError(f"Backup verification failed for {target}: {verification}")

    keep_count = keep if keep is not None else settings.backup_keep
    keep_count = max(1, keep_count)
    backups = sorted(
        (
            path
            for path in backup_dir.iterdir()
            if path.is_file() and path.name.startswith("radar-") and path.name.endswith(".db")
        ),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
    )
    removed: list[Path] = []
    for old in backups[:-keep_count] if len(backups) > keep_count else []:
        try:
            old.unlink()
            removed.append(old)
        except OSError:
            pass

    try:
        size_bytes = target.stat().st_size
    except OSError as exc:
        raise BackupError(f"Cannot stat backup {target}: {exc}") from exc
    return BackupResult(path=target, size_bytes=size_bytes, removed=tuple(removed))


def check_integrity(db: Database) -> IntegrityResult:
    if not db.path.is_file():
        return IntegrityResult(ok=False, detail=f"database file not found: {db.path}")
    try:
        with db.read() as conn:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            with contextlib.suppress(sqlite3.Error):
                conn.execute("PRAGMA optimize").fetchall()
    except (sqlite3.Error, DatabaseError) as exc:
        return IntegrityResult(ok=False, detail=str(exc))
    details = [str(row[0]) for row in rows]
    ok = details == ["ok"]
    return IntegrityResult(ok=ok, detail="; ".join(details) if details else "no result")


class EmptyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def handle_backup(ctx: JobContext, payload: Any) -> None:
    del payload
    now = ctx.clock.now()
    ctx.set_progress(percent=10, message="backing up database")
    try:
        result = backup_database(ctx.config, ctx.db, now=now)
    except BackupError as exc:
        raise RetryableJobError(str(exc)) from exc

    record = {
        "path": str(result.path),
        "at": format_utc(now),
        "size_bytes": result.size_bytes,
        "removed": [path.name for path in result.removed],
    }
    KvRepo(ctx.db).set_json(BACKUP_LAST_KEY, record, now=now)
    ctx.set_progress(percent=100, message="backup complete")
    ctx.log.info(
        "backup created: %s (%d bytes, removed=%d)",
        result.path,
        result.size_bytes,
        len(result.removed),
        extra={"event": "backup_created"},
    )


async def handle_integrity(ctx: JobContext, payload: Any) -> None:
    del payload
    now = ctx.clock.now()
    result = check_integrity(ctx.db)
    KvRepo(ctx.db).set_json(
        INTEGRITY_LAST_KEY,
        {"ok": result.ok, "detail": result.detail, "at": format_utc(now)},
        now=now,
    )
    if not result.ok:
        ctx.log.error(
            "integrity check failed: %s",
            result.detail,
            extra={"event": "integrity_failed"},
        )
        raise PermanentJobError(f"integrity_check failed: {result.detail}")
    ctx.log.info("integrity check ok", extra={"event": "integrity_ok"})


def _as_record(value: object) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    return None


async def handle_status_note(ctx: JobContext, payload: Any) -> None:
    del payload
    now = ctx.clock.now()
    kv = KvRepo(ctx.db)
    jobs_summary = JobsRepo(ctx.db).summary(now=now)
    sources = SourcesRepo(ctx.db).list()
    schedules = SchedulesRepo(ctx.db).list()
    heartbeat_value = kv.get_json(HEARTBEAT_KEY)
    heartbeat = heartbeat_value if isinstance(heartbeat_value, str) else None

    db_size_bytes = ctx.db.path.stat().st_size if ctx.db.path.is_file() else 0
    disk_free_bytes: int | None = None
    if ctx.config.data_dir.exists():
        with contextlib.suppress(OSError):
            disk_free_bytes = shutil.disk_usage(ctx.config.data_dir).free
    backup_dir = ctx.config.resolved_backup_dir
    backups = (
        sorted(path.name for path in backup_dir.glob("radar-*.db") if path.is_file())
        if backup_dir.is_dir()
        else []
    )

    context: dict[str, Any] = {
        "generated_at": now,
        "db_path": str(ctx.db.path),
        "db_size_bytes": db_size_bytes,
        "disk_free_bytes": disk_free_bytes,
        "heartbeat": heartbeat,
        "jobs_summary": jobs_summary,
        "sources": sources,
        "schedules": schedules,
        "backup_last": _as_record(kv.get_json(BACKUP_LAST_KEY)),
        "integrity_last": _as_record(kv.get_json(INTEGRITY_LAST_KEY)),
        "backups": backups,
    }
    artifact = ctx.vault.write_machine_file(
        owner="core",
        path=STATUS_NOTE_PATH,
        template="core:status_note.md.j2",
        context=context,
        frontmatter={
            "type": "radar-status",
            "generator": "radar",
            "owner": "core",
            "generated_at": format_utc(now),
        },
    )
    ctx.log.info(
        "status note updated: %s",
        artifact.path,
        extra={"event": "status_note_updated"},
    )


def _sync_report_context(report: SyncReport | None) -> dict[str, int] | None:
    if report is None:
        return None
    return {
        "created": report.created,
        "updated": report.updated,
        "disabled": report.disabled,
        "unchanged": report.unchanged,
    }


async def handle_sync_sources(ctx: JobContext, payload: Any) -> None:
    del payload
    now = ctx.clock.now()
    ctx.set_progress(percent=10, message="reading sources note")
    outcome = sync_vault_sources(ctx.config, ctx.db, now=now)

    if outcome.error is not None:
        ctx.log.warning(
            "sources note sync skipped: %s",
            outcome.error,
            extra={"event": "sources_note_sync_error"},
        )
    else:
        report = outcome.report
        assert report is not None  # a successful outcome always carries a report
        ctx.log.info(
            "sources note synced: created=%d updated=%d disabled=%d unchanged=%d",
            report.created,
            report.updated,
            report.disabled,
            report.unchanged,
            extra={
                "event": "sources_note_synced",
                "sources_created": report.created,
                "sources_updated": report.updated,
                "sources_disabled": report.disabled,
                "sources_unchanged": report.unchanged,
            },
        )
        if outcome.pending_removals:
            ctx.log.warning(
                "sources pending removal (will disable after %d scans): %s",
                REMOVAL_GRACE_SCANS,
                ", ".join(f"{item.id} ({item.count})" for item in outcome.pending_removals),
                extra={"event": "sources_note_pending_removal"},
            )

    await _write_sources_status_note(ctx, outcome, now=now)
    ctx.set_progress(percent=100, message="sources sync complete")


async def _write_sources_status_note(
    ctx: JobContext,
    outcome: VaultSyncOutcome,
    *,
    now: datetime,
) -> None:
    """Rewrite ``_machine/sources.md`` only when the visible sources state changes."""
    sources = SourcesRepo(ctx.db).list()
    report_ctx = _sync_report_context(outcome.report)
    signature_payload: dict[str, Any] = {
        "template_version": 2,
        "note_path": str(ctx.config.sources_note),
        "note_error": outcome.error,
        "report": report_ctx,
        "pending_removals": [
            {"id": item.id, "count": item.count} for item in outcome.pending_removals
        ],
        "sources": [
            {
                "id": source.id,
                "title": source.title,
                "adapter": source.adapter,
                "endpoint": source.endpoint,
                "enabled": source.enabled,
                "status": source.status,
                "consecutive_failures": source.consecutive_failures,
                "last_success_at": (
                    format_utc(source.last_success_at)
                    if source.last_success_at is not None
                    else None
                ),
                "last_error": source.last_error,
            }
            for source in sources
        ],
    }
    encoded = json.dumps(
        signature_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    signature = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    kv = KvRepo(ctx.db)
    target = ctx.config.vault_root / SOURCES_STATUS_NOTE_PATH
    if kv.get_json(SOURCES_STATUS_SIGNATURE_KEY) == signature and target.is_file():
        return

    artifact = ctx.vault.write_machine_file(
        owner="core",
        path=SOURCES_STATUS_NOTE_PATH,
        template="core:sources_note.md.j2",
        context={
            "generated_at": now,
            "note_path": str(ctx.config.sources_note),
            "note_error": outcome.error,
            "report": report_ctx,
            "pending_removals": outcome.pending_removals,
            "grace_scans": REMOVAL_GRACE_SCANS,
            "sources": sources,
        },
        frontmatter={
            "type": "radar-sources",
            "generator": "radar",
            "owner": "core",
            "generated_at": format_utc(now),
        },
    )
    kv.set_json(SOURCES_STATUS_SIGNATURE_KEY, signature, now=now)
    ctx.log.info(
        "sources status note updated: %s",
        artifact.path,
        extra={"event": "sources_status_note_updated"},
    )


async def handle_prune_jobs(ctx: JobContext, payload: Any) -> None:
    del payload
    now = ctx.clock.now()
    days = ctx.config.job_retention_days
    if days <= 0:
        ctx.log.info(
            "job retention disabled; skipping prune", extra={"event": "jobs_prune_skipped"}
        )
        return
    cutoff = now - timedelta(days=days)
    deleted = JobsRepo(ctx.db).purge_finished(statuses=("done",), before=cutoff)
    KvRepo(ctx.db).set_json(
        PRUNE_LAST_KEY,
        {"deleted": deleted, "older_than_days": days, "at": format_utc(now)},
        now=now,
    )
    ctx.log.info(
        "pruned %d done job(s) older than %d day(s)",
        deleted,
        days,
        extra={"event": "jobs_pruned"},
    )


def build_maintenance_handlers() -> list[HandlerSpec]:
    return [
        HandlerSpec(
            type="core.backup",
            payload_model=EmptyPayload,
            run=handle_backup,
            concurrency_group="maintenance",
            priority=10,
            timeout_seconds=300,
            max_attempts=2,
            backoff_base_seconds=60.0,
            backoff_max_seconds=3600.0,
        ),
        HandlerSpec(
            type="core.integrity",
            payload_model=EmptyPayload,
            run=handle_integrity,
            concurrency_group="maintenance",
            priority=10,
            timeout_seconds=300,
            max_attempts=2,
            backoff_base_seconds=60.0,
            backoff_max_seconds=3600.0,
        ),
        HandlerSpec(
            type="core.status_note",
            payload_model=EmptyPayload,
            run=handle_status_note,
            concurrency_group="maintenance",
            priority=10,
            timeout_seconds=60,
            max_attempts=3,
            backoff_base_seconds=30.0,
            backoff_max_seconds=300.0,
        ),
        HandlerSpec(
            type="core.sync_sources",
            payload_model=EmptyPayload,
            run=handle_sync_sources,
            concurrency_group="maintenance",
            priority=20,
            timeout_seconds=60,
            max_attempts=2,
            backoff_base_seconds=30.0,
            backoff_max_seconds=300.0,
        ),
        HandlerSpec(
            type="core.prune_jobs",
            payload_model=EmptyPayload,
            run=handle_prune_jobs,
            concurrency_group="maintenance",
            priority=10,
            timeout_seconds=60,
            max_attempts=2,
            backoff_base_seconds=60.0,
            backoff_max_seconds=3600.0,
        ),
    ]


def build_core_schedules(
    timezone: str,
    *,
    sources_sync_seconds: int = 60,
) -> list[ScheduleSpec]:
    return [
        ScheduleSpec(
            id="core.backup",
            job_type="core.backup",
            kind="cron",
            cron="0 3 * * *",
            timezone=timezone,
            misfire_policy="coalesce",
            grace_seconds=300,
            payload={},
        ),
        ScheduleSpec(
            id="core.integrity",
            job_type="core.integrity",
            kind="cron",
            cron="0 4 * * 0",
            timezone=timezone,
            misfire_policy="coalesce",
            grace_seconds=300,
            payload={},
        ),
        ScheduleSpec(
            id="core.status_note",
            job_type="core.status_note",
            kind="interval",
            interval_seconds=900,
            timezone=timezone,
            misfire_policy="coalesce",
            grace_seconds=300,
            payload={},
        ),
        ScheduleSpec(
            id="core.sync_sources",
            job_type="core.sync_sources",
            kind="interval",
            interval_seconds=sources_sync_seconds,
            timezone=timezone,
            misfire_policy="coalesce",
            grace_seconds=60,
            payload={},
        ),
        ScheduleSpec(
            id="core.prune_jobs",
            job_type="core.prune_jobs",
            kind="cron",
            cron="30 4 * * *",
            timezone=timezone,
            misfire_policy="skip",
            grace_seconds=300,
            payload={},
        ),
    ]
