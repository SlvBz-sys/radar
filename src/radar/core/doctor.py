"""Health and diagnostics checks for the Radar core."""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from radar.core.config import Settings
from radar.core.db import Database
from radar.core.errors import DatabaseError, MigrationError
from radar.core.migrations import applied_versions, discover_migrations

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


def check_schema(db: Database, migrations_dir: Path) -> Check:
    try:
        migrations = discover_migrations(migrations_dir, "core")
        applied = applied_versions(db, "core")
    except (MigrationError, DatabaseError, sqlite3.Error) as exc:
        return Check("schema", "error", str(exc))

    if not migrations:
        return Check("schema", "error", f"no core migrations found in {migrations_dir}")

    known = {migration.version for migration in migrations}
    applied_versions_set = set(applied)
    unknown = sorted(applied_versions_set - known)
    pending = sorted(known - applied_versions_set)

    if unknown:
        return Check(
            "schema",
            "error",
            f"database schema is newer than code: unknown applied versions {unknown}",
        )
    if pending:
        return Check(
            "schema",
            "error",
            f"{len(pending)} pending migration(s) {pending}; run 'radar db upgrade'",
        )
    return Check("schema", "ok", f"core schema version {max(known)}")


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


def run_doctor(settings: Settings, db: Database) -> list[Check]:
    """Full diagnostics: database, WAL, schema, vault, disk space."""
    checks: list[Check] = []
    db_check = check_database(db)
    checks.append(db_check)
    if db_check.status == "ok":
        checks.append(check_wal(db))
        checks.append(check_schema(db, settings.migrations_dir / "core"))
    checks.append(check_vault(settings))
    if settings.data_dir.exists():
        checks.append(check_disk(settings.data_dir, "data"))
    if settings.vault_root.exists():
        checks.append(check_disk(settings.vault_root, "vault"))
    return checks


def run_health(settings: Settings, db: Database) -> list[Check]:
    """Fast checks for container healthcheck: database readable, schema current, vault writable."""
    checks: list[Check] = []
    db_check = check_database(db)
    checks.append(db_check)
    if db_check.status == "ok":
        checks.append(check_schema(db, settings.migrations_dir / "core"))
    checks.append(check_vault(settings))
    return checks
