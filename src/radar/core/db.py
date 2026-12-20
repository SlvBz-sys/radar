"""SQLite connection helpers and transaction management."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from radar.core.errors import DatabaseError

BUSY_TIMEOUT_MS = 5000


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        with suppress(sqlite3.Error):
            conn.execute("ROLLBACK")


def open_connection(path: Path) -> sqlite3.Connection:
    """Open a connection with Radar PRAGMAs applied.

    The database file is created with owner-only permissions when possible. WAL journal mode is
    persistent for the database file; the remaining PRAGMAs are per connection.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.touch(exist_ok=True, mode=0o600)
            os.chmod(path, 0o600)
        except OSError:
            # Let sqlite3 produce the authoritative error if the path is unusable.
            pass

        conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn
    except sqlite3.Error as exc:
        raise DatabaseError(f"Cannot open SQLite database {path}: {exc}") from exc


class Database:
    """Short-lived connections to one SQLite database file.

    Reads use ``read()``; writes go through ``write()`` which wraps the block in
    ``BEGIN IMMEDIATE`` and commits or rolls back. No connection or transaction may be shared
    across threads or held open across network awaits.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = open_connection(self.path)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        conn = open_connection(self.path)
        try:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise DatabaseError(f"Cannot start write transaction: {exc}") from exc

            try:
                yield conn
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                _rollback_quietly(conn)
                raise DatabaseError(str(exc)) from exc
            except BaseException:
                _rollback_quietly(conn)
                raise
        finally:
            conn.close()
