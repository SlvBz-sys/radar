from __future__ import annotations

import os
import shutil
import sqlite3
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from radar.core.collect.sync import sync_sources
from radar.core.config import Settings
from radar.core.constants import (
    BACKUP_LAST_KEY,
    HEARTBEAT_KEY,
    INTEGRITY_LAST_KEY,
    PRUNE_LAST_KEY,
)
from radar.core.db import Database, open_connection
from radar.core.errors import BackupError, PermanentJobError, RetryableJobError
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.maintenance import (
    STATUS_NOTE_PATH,
    BackupResult,
    EmptyPayload,
    IntegrityResult,
    backup_database,
    build_core_schedules,
    build_maintenance_handlers,
    check_integrity,
    handle_backup,
    handle_integrity,
    handle_prune_jobs,
    handle_status_note,
)
from radar.core.repositories.artifacts import ArtifactsRepo
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.timeutil import format_utc
from radar.core.vault.formatter import VaultFormatter
from tests.helpers import FakeClock, StubHttpClient

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)
DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def _ctx(
    settings: Settings,
    database: Database,
    clock: FakeClock,
    vault: VaultFormatter | None = None,
) -> RuntimeJobContext:
    return RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=clock,
        db=database,
        http=StubHttpClient(),
        vault=vault if vault is not None else VaultFormatter(settings, database),
        log=get_logger("test.maintenance"),
    )


def _backup_files(settings: Settings) -> list[Path]:
    backup_dir = settings.resolved_backup_dir
    if not backup_dir.is_dir():
        return []
    return sorted(backup_dir.glob("radar-*.db"))


def test_backup_database_creates_verified_backup_and_retains_newest(
    settings: Settings, database: Database
) -> None:
    backup_dir = settings.resolved_backup_dir

    first = backup_database(settings, database, now=T0, keep=2)
    assert first.path.name == "radar-20261220-070000.db"
    assert first.path.is_file()
    assert first.size_bytes == first.path.stat().st_size
    assert first.removed == ()
    assert backup_dir.stat().st_mode & 0o777 == 0o700
    assert first.path.stat().st_mode & 0o777 == 0o600

    # The backup is a complete, readable SQLite database.
    conn = sqlite3.connect(first.path)
    try:
        names = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        conn.close()
    assert {"sources", "raw_items", "jobs", "artifacts"} <= names

    second = backup_database(settings, database, now=T0 + timedelta(seconds=1), keep=2)
    assert second.path.name == "radar-20261220-070001.db"
    third = backup_database(settings, database, now=T0 + timedelta(seconds=2), keep=2)
    assert third.removed == (first.path,)
    assert not first.path.exists()
    remaining = _backup_files(settings)
    assert [p.name for p in remaining] == [second.path.name, third.path.name]


def test_backup_same_second_gets_unique_suffix(settings: Settings, database: Database) -> None:
    first = backup_database(settings, database, now=T0, keep=10)
    second = backup_database(settings, database, now=T0, keep=10)
    assert second.path != first.path
    assert second.path.name == "radar-20261220-070000-1.db"
    assert len(_backup_files(settings)) == 2


def test_backup_missing_database_raises(settings: Settings, tmp_path: Path) -> None:
    db = Database(tmp_path / "missing.db")
    with pytest.raises(BackupError, match="not found"):
        backup_database(settings, db, now=T0)


def test_backup_low_disk_raises_without_new_file(
    settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    free = database.path.stat().st_size + 100  # below the configured safety margin

    def fake_usage(path: object) -> DiskUsage:
        del path
        return DiskUsage(total=free * 2, used=free, free=free)

    monkeypatch.setattr("radar.core.maintenance.shutil.disk_usage", fake_usage)
    with pytest.raises(BackupError, match="Insufficient free space"):
        backup_database(settings, database, now=T0)
    assert _backup_files(settings) == []


def test_backup_verification_failure_removes_bad_copy(
    settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = backup_database(settings, database, now=T0, keep=10)
    monkeypatch.setattr("radar.core.maintenance._verify_backup", lambda path: "corrupt")
    with pytest.raises(BackupError, match="verification failed"):
        backup_database(settings, database, now=T0 + timedelta(seconds=1), keep=10)
    assert _backup_files(settings) == [existing.path]


async def test_handle_backup_writes_kv_and_maps_errors(
    settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock(T0)
    ctx = _ctx(settings, database, clock)

    await handle_backup(ctx, EmptyPayload())
    record = KvRepo(database).get_json(BACKUP_LAST_KEY)
    backups = _backup_files(settings)
    assert len(backups) == 1
    assert isinstance(record, dict)
    assert record["path"] == str(backups[0])
    assert record["at"] == format_utc(T0)
    assert record["size_bytes"] == backups[0].stat().st_size
    assert record["removed"] == []

    # BackupError is mapped to RetryableJobError for the queue.
    def fake_backup(*args: object, **kwargs: object) -> BackupResult:
        del args, kwargs
        raise BackupError("disk full")

    monkeypatch.setattr("radar.core.maintenance.backup_database", fake_backup)
    with pytest.raises(RetryableJobError, match="disk full"):
        await handle_backup(ctx, EmptyPayload())


def test_check_integrity_ok_and_missing(database: Database, tmp_path: Path) -> None:
    result = check_integrity(database)
    assert result == IntegrityResult(ok=True, detail="ok")
    missing = check_integrity(Database(tmp_path / "missing.db"))
    assert missing.ok is False
    assert "not found" in missing.detail


async def test_handle_integrity_ok_and_failure(
    settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock(T0)
    ctx = _ctx(settings, database, clock)
    await handle_integrity(ctx, EmptyPayload())
    record = KvRepo(database).get_json(INTEGRITY_LAST_KEY)
    assert record == {"ok": True, "detail": "ok", "at": format_utc(T0)}

    monkeypatch.setattr(
        "radar.core.maintenance.check_integrity",
        lambda db: IntegrityResult(ok=False, detail="corruption detected"),
    )
    with pytest.raises(PermanentJobError, match="corruption detected"):
        await handle_integrity(ctx, EmptyPayload())
    failed = KvRepo(database).get_json(INTEGRITY_LAST_KEY)
    assert isinstance(failed, dict)
    assert failed["ok"] is False
    assert failed["detail"] == "corruption detected"


async def test_handle_status_note_renders_machine_file(
    settings: Settings,
    database: Database,
    tmp_path: Path,
) -> None:
    sources_file = tmp_path / "sources.yaml"
    sources_file.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "sources": [
                    {
                        "id": "hn",
                        "title": "HN",
                        "adapter": "rss",
                        "endpoint": "https://example.com/feed",
                        "poll_interval": "30m",
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    cfg = settings.model_copy(update={"sources_file": sources_file})
    assert sync_sources(cfg, database, now=T0).created == 1

    repo = JobsRepo(database)
    done_id = repo.enqueue(type="core.noop", run_after=T0, now=T0)
    assert done_id is not None
    assert repo.claim_next(types=["core.noop"], timeouts={"core.noop": 30}, worker_id="w", now=T0)
    repo.mark_done(done_id, now=T0)
    queued_id = repo.enqueue(type="core.noop", run_after=T0, now=T0)
    assert queued_id is not None

    kv = KvRepo(database)
    kv.set_json(HEARTBEAT_KEY, format_utc(T0), now=T0)
    backup_file = settings.resolved_backup_dir / "radar-20261220-070000.db"
    settings.resolved_backup_dir.mkdir(parents=True, exist_ok=True)
    backup_file.write_bytes(b"backup")
    kv.set_json(
        BACKUP_LAST_KEY,
        {
            "path": str(backup_file),
            "at": format_utc(T0),
            "size_bytes": 6,
            "removed": [],
        },
        now=T0,
    )
    kv.set_json(
        INTEGRITY_LAST_KEY,
        {"ok": True, "detail": "ok", "at": format_utc(T0)},
        now=T0,
    )

    clock = FakeClock(T0)
    vault = VaultFormatter(cfg, database)
    ctx = _ctx(cfg, database, clock, vault)
    await handle_status_note(ctx, EmptyPayload())

    target = cfg.vault_root / STATUS_NOTE_PATH
    text = target.read_text(encoding="utf-8")
    assert text.startswith("---\ntype: radar-status\ngenerator: radar\nowner: core\n")
    assert "## Database" in text
    assert f"- path: `{database.path}`" in text
    assert "- queued: 1" in text
    assert "- running: 0" in text
    assert "- expired_leases: 0" in text
    assert "- dead_24h: 0" in text
    assert f"scheduler_heartbeat: {format_utc(T0)}" in text
    assert "- **hn** — ok, enabled=yes, failures=0" in text
    assert "`source.poll:hn` (core) — core.fetch_source, enabled, next=" in text
    assert "`core.backup` (core)" not in text  # core schedules are seeded by serve_async, not sync
    assert f"- last: `{backup_file}` at {format_utc(T0)} (6 bytes)" in text
    assert f"- local copies: {backup_file.name}" in text
    assert "- last: ok — ok at " in text

    row = ArtifactsRepo(database).get(STATUS_NOTE_PATH)
    assert row is not None
    assert row.kind == "machine"
    assert row.owner == "core"
    assert row.updated_at is None

    # Second write updates the machine file and artifact.
    clock.set(T0 + timedelta(minutes=15))
    await handle_status_note(ctx, EmptyPayload())
    text2 = target.read_text(encoding="utf-8")
    assert format_utc(T0 + timedelta(minutes=15)) in text2
    row2 = ArtifactsRepo(database).get(STATUS_NOTE_PATH)
    assert row2 is not None
    assert row2.updated_at is not None


async def test_handle_status_note_with_empty_state(settings: Settings, database: Database) -> None:
    clock = FakeClock(T0)
    ctx = _ctx(settings, database, clock)
    await handle_status_note(ctx, EmptyPayload())
    text = (settings.vault_root / STATUS_NOTE_PATH).read_text(encoding="utf-8")
    assert "scheduler_heartbeat: never" in text
    assert "## Sources\n- none configured" in text
    assert "## Schedules\n- none configured" in text
    assert "## Backups\n- last: never\n- local copies: none" in text
    assert "## Integrity\n- last: never" in text


async def test_handle_prune_jobs_retention(settings: Settings, database: Database) -> None:
    clock = FakeClock(T0)
    repo = JobsRepo(database)

    def add_finished(status: str, finished_at: datetime) -> int:
        job_id = repo.enqueue(type="core.noop", run_after=T0, max_attempts=3, now=T0)
        assert job_id is not None
        claimed = repo.claim_next(
            types=["core.noop"],
            timeouts={"core.noop": 30},
            worker_id="w",
            now=T0,
        )
        assert claimed is not None
        if status == "done":
            repo.mark_done(job_id, now=finished_at)
        elif status == "dead":
            repo.mark_dead(job_id, error="boom", now=finished_at)
        else:
            repo.mark_cancelled(job_id, reason="stop", now=finished_at)
        return job_id

    old_done = add_finished("done", T0)
    recent_done = add_finished("done", T0 + timedelta(days=50))
    old_dead = add_finished("dead", T0)
    old_cancelled = add_finished("cancelled", T0)
    queued = repo.enqueue(type="core.noop", run_after=T0 + timedelta(days=101), now=T0)
    assert queued is not None

    clock.set(T0 + timedelta(days=100))
    ctx = _ctx(settings, database, clock)
    await handle_prune_jobs(ctx, EmptyPayload())

    assert repo.get(old_done) is None
    assert repo.get(recent_done) is not None
    assert repo.get(old_dead) is not None
    assert repo.get(old_cancelled) is not None
    assert repo.get(queued) is not None
    record = KvRepo(database).get_json(PRUNE_LAST_KEY)
    assert record == {
        "deleted": 1,
        "older_than_days": 90,
        "at": format_utc(T0 + timedelta(days=100)),
    }

    # job_retention_days=0 disables pruning.
    disabled = settings.model_copy(update={"job_retention_days": 0})
    old_done2 = add_finished("done", T0)
    await handle_prune_jobs(_ctx(disabled, database, clock), EmptyPayload())
    assert repo.get(old_done2) is not None


def test_core_schedules_and_handlers_metadata() -> None:
    schedules = {spec.id: spec for spec in build_core_schedules("Europe/Moscow")}
    assert set(schedules) == {
        "core.backup",
        "core.integrity",
        "core.status_note",
        "core.sync_sources",
        "core.prune_jobs",
    }
    assert schedules["core.backup"].kind == "cron"
    assert schedules["core.backup"].cron == "0 3 * * *"
    assert schedules["core.backup"].misfire_policy == "coalesce"
    assert schedules["core.integrity"].cron == "0 4 * * 0"
    assert schedules["core.status_note"].kind == "interval"
    assert schedules["core.status_note"].interval_seconds == 900
    assert schedules["core.sync_sources"].kind == "interval"
    assert schedules["core.sync_sources"].interval_seconds == 60
    assert schedules["core.sync_sources"].misfire_policy == "coalesce"
    assert schedules["core.prune_jobs"].cron == "30 4 * * *"
    assert schedules["core.prune_jobs"].misfire_policy == "skip"
    assert all(spec.timezone == "Europe/Moscow" for spec in schedules.values())

    custom_schedules = {
        spec.id: spec for spec in build_core_schedules("UTC", sources_sync_seconds=120)
    }
    assert custom_schedules["core.sync_sources"].interval_seconds == 120
    assert custom_schedules["core.sync_sources"].timezone == "UTC"

    handlers = {spec.type: spec for spec in build_maintenance_handlers()}
    assert set(handlers) == {
        "core.backup",
        "core.integrity",
        "core.status_note",
        "core.sync_sources",
        "core.prune_jobs",
    }
    assert all(spec.concurrency_group == "maintenance" for spec in handlers.values())
    assert handlers["core.sync_sources"].priority == 20
    assert all(
        spec.priority == 10 for name, spec in handlers.items() if name != "core.sync_sources"
    )


def test_backup_file_permissions_and_existing_db_not_modified(
    settings: Settings, database: Database
) -> None:
    before = database.path.read_bytes()[:64]
    backup = backup_database(settings, database, now=T0)
    assert backup.path.exists()
    assert os.access(backup.path, os.R_OK)
    assert database.path.read_bytes()[:64] == before
    # Cleanup helper check: `shutil` import is available for disk checks in tests.
    assert shutil.disk_usage(settings.data_dir).total > 0
    # Verify the DB connection helper is still usable after VACUUM INTO.
    conn = open_connection(database.path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 1
    finally:
        conn.close()
