from __future__ import annotations

from pathlib import Path

import pytest

from radar.core.config import Settings
from radar.core.db import Database, open_connection
from radar.core.errors import MigrationError
from radar.core.migrations import (
    applied_versions,
    apply_pending,
    discover_migrations,
)

CORE_TABLES = {
    "schema_migrations",
    "sources",
    "raw_items",
    "jobs",
    "schedules",
    "artifacts",
    "kv",
}
CORE_TRIGGERS = {"raw_items_ai", "raw_items_ad", "raw_items_au"}


def _table_names(db: Database) -> set[str]:
    with db.read() as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row["name"]) for row in rows}


def _trigger_names(db: Database) -> set[str]:
    with db.read() as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
    return {str(row["name"]) for row in rows}


def test_apply_creates_full_schema(database: Database) -> None:
    tables = _table_names(database)
    assert tables >= CORE_TABLES
    assert "raw_items_fts" in tables
    assert _trigger_names(database) >= CORE_TRIGGERS

    with database.read() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        assert mode is not None
        assert str(mode[0]).lower() == "wal"
        rows = conn.execute(
            "SELECT scope, version, name FROM schema_migrations ORDER BY scope, version"
        ).fetchall()
    assert [(row["scope"], row["version"], row["name"]) for row in rows] == [
        ("core", 1, "core_init")
    ]
    assert set(applied_versions(database, "core")) == {1}
    assert applied_versions(database, "module:processing") == {}


def test_second_apply_is_noop(settings: Settings, database: Database) -> None:
    applied = apply_pending(database, settings.migrations_dir / "core", scope="core")
    assert applied == []
    with database.read() as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM schema_migrations").fetchone()
        assert count is not None
        assert count["n"] == 1


def test_database_file_permissions(settings: Settings, database: Database) -> None:
    mode = database.path.stat().st_mode & 0o777
    assert mode == 0o600


def test_fts_triggers_track_insert_update_delete(database: Database) -> None:
    now = "2026-12-20T00:00:00.000000Z"
    with database.write() as conn:
        conn.execute(
            "INSERT INTO sources (id, title, adapter, endpoint, poll_interval_seconds, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("src", "Source", "rss", "https://example.com/feed", 1800, now, now),
        )
        conn.execute(
            "INSERT INTO raw_items (source_id, external_id, title, summary, raw_payload, "
            "payload_hash, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "src",
                "ext-1",
                "Proxmox update",
                "hypervisor news",
                '{"id": "ext-1"}',
                "h1",
                now,
                now,
            ),
        )

    def match(term: str) -> int:
        with database.read() as conn:
            rows = conn.execute(
                "SELECT rowid FROM raw_items_fts WHERE raw_items_fts MATCH ?", (term,)
            ).fetchall()
        return len(rows)

    assert match("proxmox") == 1
    assert match("kubernetes") == 0

    with database.write() as conn:
        conn.execute(
            "UPDATE raw_items SET title = ?, summary = ?, payload_hash = ?, revision = 2 "
            "WHERE external_id = ?",
            ("Kubernetes release", "containers news", "h2", "ext-1"),
        )
    assert match("proxmox") == 0
    assert match("hypervisor") == 0
    assert match("kubernetes") == 1
    assert match("containers") == 1

    with database.write() as conn:
        conn.execute("DELETE FROM raw_items WHERE external_id = ?", ("ext-1",))
    assert match("kubernetes") == 0


def test_failed_migration_rolls_back_everything(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_bad.sql").write_text(
        "CREATE TABLE should_rollback (id INTEGER PRIMARY KEY);\nCREATE TABLE broken (;\n",
        encoding="utf-8",
    )
    db = Database(tmp_path / "radar.db")

    with pytest.raises(MigrationError, match=r"core:1"):
        apply_pending(db, migrations, scope="core")

    tables = _table_names(db)
    assert "should_rollback" not in tables
    assert "broken" not in tables
    assert "schema_migrations" in tables
    assert applied_versions(db, "core") == {}


def test_forward_migration_and_newer_database_detection(tmp_path: Path) -> None:
    first = tmp_path / "first"
    first.mkdir()
    (first / "0001_init.sql").write_text("CREATE TABLE one (id INTEGER PRIMARY KEY);\n")
    second = tmp_path / "second"
    second.mkdir()
    (second / "0001_init.sql").write_text("CREATE TABLE one (id INTEGER PRIMARY KEY);\n")
    (second / "0002_more.sql").write_text("CREATE TABLE two (id INTEGER PRIMARY KEY);\n")
    db = Database(tmp_path / "radar.db")

    assert [m.version for m in apply_pending(db, first)] == [1]
    assert [m.version for m in apply_pending(db, second)] == [2]
    assert set(applied_versions(db)) == {1, 2}

    with pytest.raises(MigrationError, match="newer than code"):
        apply_pending(db, first)


def test_empty_migration_file_is_rejected(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_empty.sql").write_text("  \n", encoding="utf-8")
    db = Database(tmp_path / "radar.db")
    with pytest.raises(MigrationError, match="empty"):
        apply_pending(db, migrations)


@pytest.mark.parametrize(
    "names",
    [
        ["0001_a.sql", "0001_b.sql"],
        ["bad-name.sql"],
        ["1_short.sql"],
    ],
)
def test_discover_migrations_rejects_bad_names_and_duplicates(
    tmp_path: Path, names: list[str]
) -> None:
    for name in names:
        (tmp_path / name).write_text("SELECT 1;\n", encoding="utf-8")
    with pytest.raises(MigrationError):
        discover_migrations(tmp_path, "core")


def test_discover_migrations_missing_dir(tmp_path: Path) -> None:
    with pytest.raises(MigrationError, match="not found"):
        discover_migrations(tmp_path / "absent", "core")


def test_discover_migrations_ignores_non_sql_files(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("docs", encoding="utf-8")
    (tmp_path / "0002_c.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (tmp_path / "subdir").mkdir()
    (tmp_path / "0001_a.sql").write_text("SELECT 1;\n", encoding="utf-8")
    migrations = discover_migrations(tmp_path, "core")
    assert [m.version for m in migrations] == [1, 2]
    assert [m.scope for m in migrations] == ["core", "core"]


def test_open_connection_on_unwritable_path_raises_database_error(tmp_path: Path) -> None:
    from radar.core.errors import DatabaseError

    directory = tmp_path / "as-directory"
    directory.mkdir()
    with pytest.raises(DatabaseError):
        open_connection(directory)
