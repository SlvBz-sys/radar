"""Health and diagnostics checks for the Radar core and enabled modules."""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from radar.core.config import Settings
from radar.core.constants import HEARTBEAT_KEY
from radar.core.db import Database
from radar.core.errors import DatabaseError, MigrationError
from radar.core.migrations import applied_versions, discover_migrations
from radar.core.modules import LoadedModules
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.timeutil import now_utc, parse_utc

CheckStatus = Literal["ok", "warning", "error"]

FREE_SPACE_WARNING_BYTES = 5 * 1024**3
FREE_SPACE_WARNING_PERCENT = 15.0


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: CheckStatus
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


def has_failures(checks: Sequence[Check]) -> bool:
    """True if at least one check has status 'error'."""
    return any(check.status == "error" for check in checks)


def format_checks(checks: Sequence[Check]) -> str:
    """Human-readable multi-line rendering of checks."""
    labels: dict[CheckStatus, str] = {"ok": "OK", "warning": "WARN", "error": "FAIL"}
    return "\n".join(f"[{labels[check.status]}] {check.name}: {check.detail}" for check in checks)


def check_database(db: Database) -> Check:
    if not db.path.is_file():
        return Check(
            "database",
            "error",
            f"database file not found: {db.path} (run 'radar db upgrade')",
        )
    try:
        with db.read() as conn:
            conn.execute("SELECT 1").fetchone()
        size = db.path.stat().st_size
    except (DatabaseError, OSError, sqlite3.Error) as exc:
        return Check("database", "error", f"cannot open database {db.path}: {exc}")
    return Check("database", "ok", f"{db.path} ({size} bytes)")


def check_wal(db: Database) -> Check:
    try:
        with db.read() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
    except (DatabaseError, sqlite3.Error) as exc:
        return Check("wal", "error", f"cannot read journal_mode: {exc}")
    mode = str(row[0]).lower() if row is not None else ""
    if mode != "wal":
        return Check("wal", "error", f"journal_mode is {mode or 'unknown'!r}, expected 'wal'")
    return Check("wal", "ok", "journal_mode=wal")


def check_scope_schema(
    db: Database,
    migrations_dir: Path,
    *,
    scope: str,
    check_name: str,
    label: str,
) -> Check:
    """Check that all migrations of one scope are applied and nothing newer is present."""
    try:
        migrations = discover_migrations(migrations_dir, scope)
        applied = applied_versions(db, scope)
    except (MigrationError, DatabaseError, sqlite3.Error) as exc:
        return Check(check_name, "error", str(exc))

    if not migrations:
        return Check(check_name, "error", f"no {label} migrations found in {migrations_dir}")

    known = {migration.version for migration in migrations}
    applied_versions_set = set(applied)
    unknown = sorted(applied_versions_set - known)
    pending = sorted(known - applied_versions_set)

    if unknown:
        return Check(
            check_name,
            "error",
            f"database schema is newer than code: unknown applied versions {unknown}",
        )
    if pending:
        return Check(
            check_name,
            "error",
            f"{len(pending)} pending migration(s) {pending}; run 'radar db upgrade'",
        )
    return Check(check_name, "ok", f"{label} schema version {max(known)}")


def check_schema(db: Database, migrations_dir: Path) -> Check:
    return check_scope_schema(
        db,
        migrations_dir,
        scope="core",
        check_name="schema",
        label="core",
    )


def check_module_schemas(db: Database, modules: LoadedModules) -> list[Check]:
    checks: list[Check] = []
    for name, migrations_dir in modules.migrations():
        checks.append(
            check_scope_schema(
                db,
                migrations_dir,
                scope=f"module:{name}",
                check_name=f"schema:module:{name}",
                label=f"module {name}",
            )
        )
    return checks


def check_heartbeat(
    settings: Settings,
    db: Database,
    now: datetime,
    *,
    strict: bool,
) -> Check:
    """Check scheduler heartbeat freshness; strict turns stale/missing into an error."""
    fail_status: CheckStatus = "error" if strict else "warning"
    try:
        value = KvRepo(db).get_json(HEARTBEAT_KEY)
    except (DatabaseError, sqlite3.Error) as exc:
        return Check("heartbeat", fail_status, f"cannot read scheduler heartbeat: {exc}")

    if not isinstance(value, str):
        return Check(
            "heartbeat",
            fail_status,
            "scheduler heartbeat missing (is 'radar serve' running?)",
        )
    try:
        beat = parse_utc(value)
    except ValueError:
        return Check("heartbeat", fail_status, f"invalid heartbeat timestamp: {value!r}")

    age_seconds = (now - beat).total_seconds()
    max_age = max(3.0 * settings.scheduler_tick_seconds, 1.0)
    if age_seconds > max_age:
        return Check(
            "heartbeat",
            fail_status,
            f"stale scheduler heartbeat: last tick {age_seconds:.1f}s ago (max {max_age:.1f}s)",
        )
    return Check("heartbeat", "ok", f"last tick {age_seconds:.1f}s ago")


def check_jobs(db: Database, now: datetime) -> Check:
    try:
        summary = JobsRepo(db).summary(now=now)
    except (DatabaseError, sqlite3.Error) as exc:
        return Check("jobs", "error", f"cannot read jobs: {exc}")

    detail = f"queued={summary.queued}, running={summary.running}, dead_24h={summary.dead_24h}"
    if summary.expired_leases > 0:
        return Check(
            "jobs",
            "error",
            f"{summary.expired_leases} running job(s) with expired lease; {detail}",
        )
    return Check("jobs", "ok", detail)


def check_vault(settings: Settings) -> Check:
    vault = settings.vault_root
    if not vault.exists():
        return Check("vault", "error", f"vault_root does not exist: {vault}")
    if not vault.is_dir():
        return Check("vault", "error", f"vault_root is not a directory: {vault}")

    probe = vault / f".radar-doctor-{uuid.uuid4().hex}.tmp"
    try:
        probe.write_text("", encoding="utf-8")
    except OSError as exc:
        return Check("vault", "error", f"vault_root is not writable: {vault} ({exc})")
    finally:
        with contextlib.suppress(OSError):
            probe.unlink(missing_ok=True)
    return Check("vault", "ok", str(vault))


def check_disk(path: Path, label: str) -> Check:
    try:
        usage = shutil.disk_usage(path)
    except OSError as exc:
        return Check(f"disk_{label}", "error", f"cannot read disk usage for {path}: {exc}")

    free_gib = usage.free / (1024**3)
    free_percent = (usage.free / usage.total * 100.0) if usage.total else 0.0
    detail = f"{path}: free {free_gib:.1f} GiB ({free_percent:.0f}%)"
    if usage.free < FREE_SPACE_WARNING_BYTES or free_percent < FREE_SPACE_WARNING_PERCENT:
        return Check(f"disk_{label}", "warning", f"low disk space — {detail}")
    return Check(f"disk_{label}", "ok", detail)


def run_doctor(
    settings: Settings,
    db: Database,
    now: datetime | None = None,
    *,
    modules: LoadedModules | None = None,
) -> list[Check]:
    """Full diagnostics: database, WAL, core/module schema, jobs, heartbeat, vault, disk."""
    now_dt = now if now is not None else now_utc()
    loaded = modules if modules is not None else LoadedModules()
    checks: list[Check] = []
    db_check = check_database(db)
    checks.append(db_check)
    if db_check.status == "ok":
        checks.append(check_wal(db))
        schema_check = check_schema(db, settings.migrations_dir / "core")
        checks.append(schema_check)
        if schema_check.status == "ok":
            checks.extend(check_module_schemas(db, loaded))
            checks.append(check_jobs(db, now_dt))
            checks.append(check_heartbeat(settings, db, now_dt, strict=False))
    checks.append(check_vault(settings))
    if settings.data_dir.exists():
        checks.append(check_disk(settings.data_dir, "data"))
    if settings.vault_root.exists():
        checks.append(check_disk(settings.vault_root, "vault"))
    return checks


def run_health(
    settings: Settings,
    db: Database,
    now: datetime | None = None,
    *,
    modules: LoadedModules | None = None,
) -> list[Check]:
    """Fast checks for container healthcheck: DB, schemas, fresh heartbeat, vault."""
    now_dt = now if now is not None else now_utc()
    loaded = modules if modules is not None else LoadedModules()
    checks: list[Check] = []
    db_check = check_database(db)
    checks.append(db_check)
    if db_check.status == "ok":
        schema_check = check_schema(db, settings.migrations_dir / "core")
        checks.append(schema_check)
        if schema_check.status == "ok":
            checks.extend(check_module_schemas(db, loaded))
            checks.append(check_heartbeat(settings, db, now_dt, strict=True))
    checks.append(check_vault(settings))
    return checks
