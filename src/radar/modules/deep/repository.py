"""SQL repository for deep requests."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from radar.core.db import Database
from radar.core.timeutil import format_utc, parse_utc

from .models import DeepRequest

BRIEF_NOTE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")


def _opt_str(value: object) -> str | None:
    return str(value) if value is not None else None


class DeepRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create_request(
        self,
        *,
        source: str,
        source_ref: str,
        question: str,
        context: dict[str, object],
        level: str,
        now: datetime,
    ) -> tuple[int, bool]:
        now_s = format_utc(now)
        encoded = json.dumps(context, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        with self._db.write() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO mod_deep_requests ("
                "source, source_ref, question, context_json, level, status, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)",
                (source, source_ref, question, encoded, level, now_s, now_s),
            )
            created = cursor.rowcount == 1
            if created:
                request_id = int(cursor.lastrowid or 0)
                return request_id, True
            row = conn.execute(
                "SELECT id FROM mod_deep_requests WHERE source = ? AND source_ref = ?",
                (source, source_ref),
            ).fetchone()
        if row is None:
            raise RuntimeError("deep request insert was ignored but no existing row was found")
        return int(row["id"]), False

    def find_inbox_request_id(self, *, question: str, level: str) -> int | None:
        """Find an existing inbox request for the same question and level (legacy-safe)."""
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT id FROM mod_deep_requests "
                "WHERE source = 'inbox' AND question = ? AND level = ? ORDER BY id ASC LIMIT 1",
                (question, level),
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def get_request(self, request_id: int) -> DeepRequest | None:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT * FROM mod_deep_requests WHERE id = ?", (request_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            decoded = json.loads(str(row["context_json"]))
        except json.JSONDecodeError:
            decoded = {}
        context = decoded if isinstance(decoded, dict) else {}
        return DeepRequest(
            id=int(row["id"]),
            source=str(row["source"]),
            source_ref=str(row["source_ref"]),
            question=str(row["question"]),
            context=context,
            level=str(row["level"]),
            status=str(row["status"]),
            result_path=_opt_str(row["result_path"]),
            error=_opt_str(row["error"]),
            created_at=parse_utc(str(row["created_at"])),
            updated_at=parse_utc(str(row["updated_at"])),
        )

    def mark_running(self, request_id: int, *, now: datetime) -> None:
        with self._db.write() as conn:
            conn.execute(
                "UPDATE mod_deep_requests SET status = 'running', error = NULL, updated_at = ? "
                "WHERE id = ? AND status <> 'done'",
                (format_utc(now), request_id),
            )

    def mark_done(
        self,
        request_id: int,
        *,
        result_path: str,
        now: datetime,
    ) -> None:
        with self._db.write() as conn:
            conn.execute(
                "UPDATE mod_deep_requests SET status = 'done', result_path = ?, error = NULL, "
                "updated_at = ? WHERE id = ?",
                (result_path, format_utc(now), request_id),
            )

    def mark_failed(self, request_id: int, *, error: str, now: datetime) -> None:
        with self._db.write() as conn:
            conn.execute(
                "UPDATE mod_deep_requests SET status = 'failed', error = ?, updated_at = ? "
                "WHERE id = ? AND status <> 'done'",
                (error[:500], format_utc(now), request_id),
            )

    def status_counts(self) -> dict[str, int]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM mod_deep_requests GROUP BY status"
            ).fetchall()
        return {str(row["status"]): int(row["n"]) for row in rows}

    def recent_requests(self, *, limit: int = 20) -> list[DeepRequest]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM mod_deep_requests ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        requests: list[DeepRequest] = []
        for row in rows:
            request = self.get_request(int(row["id"]))
            if request is not None:
                requests.append(request)
        return requests

    def load_brief_items(self, note_path: str) -> list[dict[str, object]]:
        with self._db.read() as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'mod_brief_items'"
            ).fetchone()
            if exists is None:
                return []
            rows = conn.execute(
                "SELECT story_key, story_id, title, url, source_id, topic_id, "
                "contour FROM mod_brief_items WHERE note_path = ? ORDER BY id ASC",
                (note_path,),
            ).fetchall()
        return [
            {
                "story_key": str(row["story_key"]),
                "story_id": int(row["story_id"]),
                "title": str(row["title"]),
                "url": _opt_str(row["url"]),
                "source_id": str(row["source_id"]),
                "topic_id": _opt_str(row["topic_id"]),
                "contour": _opt_str(row["contour"]),
            }
            for row in rows
        ]

    @staticmethod
    def brief_note_paths(vault_root: Path) -> list[Path]:
        if not vault_root.is_dir():
            return []
        return sorted(
            path
            for path in vault_root.iterdir()
            if path.is_file() and BRIEF_NOTE_RE.fullmatch(path.name)
        )


def is_deep_tables_missing(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "no such table" in message or "no such view" in message
