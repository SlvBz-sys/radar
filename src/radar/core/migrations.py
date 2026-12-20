"""Forward-only SQL migrations applied transactionally per file."""

from __future__ import annotations

import contextlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from radar.core.db import Database, open_connection
from radar.core.errors import DatabaseError, MigrationError
from radar.core.timeutil import format_utc

MIGRATION_FILE_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")

BOOTSTRAP_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    scope      TEXT    NOT NULL,
    version    INTEGER NOT NULL,
    name       TEXT    NOT NULL,
    applied_at TEXT    NOT NULL,
    PRIMARY KEY (scope, version)
) STRICT
"""


@dataclass(frozen=True, slots=True)
class Migration:
    scope: str
    version: int
    name: str
    path: Path


@dataclass(frozen=True, slots=True)
class AppliedMigration:
    scope: str
    version: int
    name: str
    applied_at: str
    path: Path


def bootstrap_schema_migrations(conn: sqlite3.Connection) -> None:
    """Create the schema_migrations table if it does not exist yet."""
    try:
        conn.execute(BOOTSTRAP_SQL)
    except sqlite3.Error as exc:
        raise MigrationError(f"Cannot create schema_migrations: {exc}") from exc


def discover_migrations(directory: Path, scope: str) -> list[Migration]:
    """Find SQL migration files in a directory, sorted by numeric version."""
    if not directory.is_dir():
        raise MigrationError(f"Migrations directory not found: {directory}")

    migrations: list[Migration] = []
    seen_versions: dict[int, Path] = {}
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix != ".sql":
            continue
        match = MIGRATION_FILE_RE.fullmatch(path.name)
        if match is None:
            raise MigrationError(
                f"Invalid migration filename {path.name!r}: expected NNNN_lowercase_name.sql"
            )
        version = int(match.group(1))
        if version in seen_versions:
            raise MigrationError(
                f"Duplicate migration version {version} in {directory}: "
                f"{seen_versions[version].name} and {path.name}"
            )
        seen_versions[version] = path
        migrations.append(Migration(scope=scope, version=version, name=match.group(2), path=path))

    migrations.sort(key=lambda migration: migration.version)
    return migrations


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def applied_versions(db: Database, scope: str = "core") -> dict[int, str]:
    """Return {version: applied_at} for a scope; empty dict if nothing is applied yet."""
    try:
        with db.read() as conn:
            if not _table_exists(conn, "schema_migrations"):
                return {}
            rows = conn.execute(
                "SELECT version, applied_at FROM schema_migrations "
                "WHERE scope = ? ORDER BY version",
                (scope,),
            ).fetchall()
            return {int(row["version"]): str(row["applied_at"]) for row in rows}
    except sqlite3.Error as exc:
        raise DatabaseError(f"Cannot read schema_migrations: {exc}") from exc


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _migration_script(migration: Migration, sql: str, applied_at: str) -> str:
    statement = sql.strip()
    if not statement.endswith(";"):
        statement += ";"
    record = (
        "INSERT INTO schema_migrations (scope, version, name, applied_at) VALUES ("
        f"{_sql_literal(migration.scope)}, {migration.version}, "
        f"{_sql_literal(migration.name)}, {_sql_literal(applied_at)});"
    )
    return f"BEGIN IMMEDIATE;\n{statement}\n{record}\nCOMMIT;\n"


def apply_pending(
    db: Database,
    migrations_dir: Path,
    scope: str = "core",
) -> list[AppliedMigration]:
    """Apply all pending migrations of a scope; return the ones applied in this call.

    Each migration runs in a single transaction together with its schema_migrations record.
    A failure rolls back both the schema changes and the record. Applied versions unknown to
    the current code (database newer than code) raise MigrationError.
    """
    migrations = discover_migrations(migrations_dir, scope)
    known_versions = {migration.version for migration in migrations}
    result: list[AppliedMigration] = []

    conn = open_connection(db.path)
    try:
        bootstrap_schema_migrations(conn)
        rows = conn.execute(
            "SELECT version FROM schema_migrations WHERE scope = ? ORDER BY version",
            (scope,),
        ).fetchall()
        applied = {int(row["version"]) for row in rows}
        unknown = sorted(applied - known_versions)
        if unknown:
            raise MigrationError(
                f"Database schema for scope {scope!r} is newer than code: "
                f"unknown applied versions {unknown}"
            )

        for migration in migrations:
            if migration.version in applied:
                continue
            try:
                sql = migration.path.read_text(encoding="utf-8")
            except OSError as exc:
                raise MigrationError(f"Cannot read migration {migration.path}: {exc}") from exc
            if not sql.strip():
                raise MigrationError(f"Migration {migration.path} is empty")

            applied_at = format_utc(datetime.now(UTC))
            script = _migration_script(migration, sql, applied_at)
            try:
                conn.executescript(script)
            except sqlite3.Error as exc:
                if conn.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                raise MigrationError(
                    f"Migration {migration.scope}:{migration.version} "
                    f"({migration.name}) failed: {exc}"
                ) from exc

            applied.add(migration.version)
            result.append(
                AppliedMigration(
                    scope=migration.scope,
                    version=migration.version,
                    name=migration.name,
                    applied_at=applied_at,
                    path=migration.path,
                )
            )
    finally:
        conn.close()

    return result
