"""Sources repository: configured sources plus runtime fetch state."""

from __future__ import annotations

import builtins
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from radar.core.db import Database
from radar.core.errors import DatabaseError
from radar.core.repositories.jobs import clean_error
from radar.core.timeutil import format_utc, parse_utc

SourceStatus = Literal["ok", "degraded", "dead", "disabled"]
SOURCE_STATUSES: tuple[SourceStatus, ...] = ("ok", "degraded", "dead", "disabled")


def _parse_status(value: object) -> SourceStatus:
    text = str(value)
    if text not in SOURCE_STATUSES:
        raise DatabaseError(f"Unknown source status in database: {text!r}")
    return text


def _required_time(value: object, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise DatabaseError(f"Expected UTC timestamp in {field_name}, got {value!r}")
    try:
        return parse_utc(value)
    except ValueError as exc:
        raise DatabaseError(f"Invalid UTC timestamp in {field_name}: {value!r}") from exc


def _optional_time(value: object, field_name: str) -> datetime | None:
    if value is None:
        return None
    return _required_time(value, field_name)


def _json_object(value: object, field_name: str) -> dict[str, Any]:
    if not isinstance(value, str):
        raise DatabaseError(f"Expected JSON text in {field_name}, got {value!r}")
    try:
        parsed: object = json.loads(value)
    except json.JSONDecodeError as exc:
        raise DatabaseError(f"Invalid JSON in {field_name}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise DatabaseError(f"Expected JSON object in {field_name}")
    return cast(dict[str, Any], parsed)


def _tags(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise DatabaseError("Expected JSON text in tags_json")
    try:
        parsed: object = json.loads(value)
    except json.JSONDecodeError as exc:
        raise DatabaseError(f"Invalid JSON in tags_json: {exc}") from exc
    if not isinstance(parsed, list):
        raise DatabaseError("Expected JSON list in tags_json")
    return tuple(str(item) for item in parsed)


@dataclass(frozen=True, slots=True)
class SourceRow:
    id: str
    title: str
    adapter: str
    endpoint: str
    poll_interval_seconds: int
    tags: tuple[str, ...]
    options: dict[str, Any]
    enabled: bool
    etag: str | None
    last_modified: str | None
    cursor: dict[str, Any]
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    consecutive_failures: int
    status: SourceStatus
    last_error: str | None
    created_at: datetime
    updated_at: datetime

    def as_dict(self) -> dict[str, object]:
        def opt_time(value: datetime | None) -> str | None:
            return format_utc(value) if value is not None else None

        return {
            "id": self.id,
            "title": self.title,
            "adapter": self.adapter,
            "endpoint": self.endpoint,
            "poll_interval_seconds": self.poll_interval_seconds,
            "tags": list(self.tags),
            "options": self.options,
            "enabled": self.enabled,
            "status": self.status,
            "etag": self.etag,
            "last_modified": self.last_modified,
            "cursor": self.cursor,
            "last_attempt_at": opt_time(self.last_attempt_at),
            "last_success_at": opt_time(self.last_success_at),
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
            "created_at": format_utc(self.created_at),
            "updated_at": format_utc(self.updated_at),
        }


def _row_to_source(row: sqlite3.Row) -> SourceRow:
    return SourceRow(
        id=str(row["id"]),
        title=str(row["title"]),
        adapter=str(row["adapter"]),
        endpoint=str(row["endpoint"]),
        poll_interval_seconds=int(row["poll_interval_seconds"]),
        tags=_tags(row["tags_json"]),
        options=_json_object(row["options_json"], "options_json"),
        enabled=bool(row["enabled"]),
        etag=cast(str | None, row["etag"]),
        last_modified=cast(str | None, row["last_modified"]),
        cursor=_json_object(row["cursor_json"], "cursor_json"),
        last_attempt_at=_optional_time(row["last_attempt_at"], "last_attempt_at"),
        last_success_at=_optional_time(row["last_success_at"], "last_success_at"),
        consecutive_failures=int(row["consecutive_failures"]),
        status=_parse_status(row["status"]),
        last_error=cast(str | None, row["last_error"]),
        created_at=_required_time(row["created_at"], "created_at"),
        updated_at=_required_time(row["updated_at"], "updated_at"),
    )


class SourcesRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, source_id: str) -> SourceRow | None:
        with self._db.read() as conn:
            row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        return _row_to_source(row) if row is not None else None

    def list(self) -> builtins.list[SourceRow]:
        with self._db.read() as conn:
            rows = conn.execute("SELECT * FROM sources ORDER BY id").fetchall()
        return [_row_to_source(row) for row in rows]

    def record_success(
        self,
        source_id: str,
        *,
        etag: str | None,
        last_modified: str | None,
        cursor: dict[str, Any],
        now: datetime,
    ) -> bool:
        now_s = format_utc(now)
        cursor_json = json.dumps(cursor, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        with self._db.write() as conn:
            cursor_obj = conn.execute(
                "UPDATE sources SET etag = ?, last_modified = ?, cursor_json = ?, "
                "last_attempt_at = ?, last_success_at = ?, consecutive_failures = 0, "
                "status = 'ok', last_error = NULL, updated_at = ? "
                "WHERE id = ? AND enabled = 1",
                (etag, last_modified, cursor_json, now_s, now_s, now_s, source_id),
            )
            return cursor_obj.rowcount == 1

    def record_failure(
        self,
        source_id: str,
        *,
        error: str,
        status: SourceStatus,
        now: datetime,
    ) -> bool:
        now_s = format_utc(now)
        with self._db.write() as conn:
            cursor_obj = conn.execute(
                "UPDATE sources SET consecutive_failures = consecutive_failures + 1, "
                "status = ?, last_error = ?, last_attempt_at = ?, updated_at = ? "
                "WHERE id = ? AND enabled = 1",
                (status, clean_error(error), now_s, now_s, source_id),
            )
            return cursor_obj.rowcount == 1

    def enable_source(self, source_id: str, *, now: datetime) -> SourceRow | None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            cursor_obj = conn.execute(
                "UPDATE sources SET enabled = 1, status = 'ok', consecutive_failures = 0, "
                "last_error = NULL, updated_at = ? WHERE id = ?",
                (now_s, source_id),
            )
            if cursor_obj.rowcount != 1:
                return None
        return self.get(source_id)
