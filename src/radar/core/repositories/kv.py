"""Key-value runtime metadata (heartbeat, small flags)."""

from __future__ import annotations

import json
from datetime import datetime

from radar.core.db import Database
from radar.core.timeutil import format_utc


class KvRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get_json(self, key: str) -> object | None:
        with self._db.read() as conn:
            row = conn.execute("SELECT value_json FROM kv WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        value: object = json.loads(str(row["value_json"]))
        return value

    def set_json(self, key: str, value: object, *, now: datetime) -> None:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO kv (key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value_json = excluded.value_json, updated_at = excluded.updated_at",
                (key, encoded, format_utc(now)),
            )

    def delete(self, key: str) -> None:
        with self._db.write() as conn:
            conn.execute("DELETE FROM kv WHERE key = ?", (key,))
