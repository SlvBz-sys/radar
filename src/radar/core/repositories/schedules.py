"""Schedule repository and row model."""

from __future__ import annotations

import builtins
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from radar.core.contracts import ScheduleSpec
from radar.core.db import Database
from radar.core.errors import DatabaseError
from radar.core.timeutil import format_utc, parse_utc


def canonical_payload_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _parse_kind(value: object) -> Literal["interval", "cron"]:
    text = str(value)
    if text not in ("interval", "cron"):
        raise DatabaseError(f"Unknown schedule kind: {text!r}")
    return cast(Literal["interval", "cron"], text)


def _parse_misfire(value: object) -> Literal["coalesce", "skip"]:
    text = str(value)
    if text not in ("coalesce", "skip"):
        raise DatabaseError(f"Unknown misfire policy: {text!r}")
    return cast(Literal["coalesce", "skip"], text)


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


@dataclass(frozen=True, slots=True)
class ScheduleRow:
    id: str
    owner: str
    job_type: str
    payload_json: str
    kind: Literal["interval", "cron"]
    interval_seconds: int | None
    cron_expr: str | None
    timezone: str
    misfire_policy: Literal["coalesce", "skip"]
    grace_seconds: int
    enabled: bool
    next_run_at: datetime
    last_run_at: datetime | None
    last_enqueued_slot: datetime | None
    created_at: datetime
    updated_at: datetime

    def payload(self) -> dict[str, Any]:
        parsed: object = json.loads(self.payload_json)
        if not isinstance(parsed, dict):
            raise DatabaseError(f"Schedule {self.id} payload is not a JSON object")
        return cast(dict[str, Any], parsed)

    def as_dict(self) -> dict[str, object]:
        def opt_time(value: datetime | None) -> str | None:
            return format_utc(value) if value is not None else None

        return {
            "id": self.id,
            "owner": self.owner,
            "job_type": self.job_type,
            "payload": self.payload(),
            "kind": self.kind,
            "interval_seconds": self.interval_seconds,
            "cron_expr": self.cron_expr,
            "timezone": self.timezone,
            "misfire_policy": self.misfire_policy,
            "grace_seconds": self.grace_seconds,
            "enabled": self.enabled,
            "next_run_at": format_utc(self.next_run_at),
            "last_run_at": opt_time(self.last_run_at),
            "last_enqueued_slot": opt_time(self.last_enqueued_slot),
            "created_at": format_utc(self.created_at),
            "updated_at": format_utc(self.updated_at),
        }


def _row_to_schedule(row: sqlite3.Row) -> ScheduleRow:
    interval_raw = row["interval_seconds"]
    return ScheduleRow(
        id=str(row["id"]),
        owner=str(row["owner"]),
        job_type=str(row["job_type"]),
        payload_json=str(row["payload_json"]),
        kind=_parse_kind(row["kind"]),
        interval_seconds=int(interval_raw) if interval_raw is not None else None,
        cron_expr=cast(str | None, row["cron_expr"]),
        timezone=str(row["timezone"]),
        misfire_policy=_parse_misfire(row["misfire_policy"]),
        grace_seconds=int(row["grace_seconds"]),
        enabled=bool(row["enabled"]),
        next_run_at=_required_time(row["next_run_at"], "next_run_at"),
        last_run_at=_optional_time(row["last_run_at"], "last_run_at"),
        last_enqueued_slot=_optional_time(row["last_enqueued_slot"], "last_enqueued_slot"),
        created_at=_required_time(row["created_at"], "created_at"),
        updated_at=_required_time(row["updated_at"], "updated_at"),
    )


class SchedulesRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, schedule_id: str) -> ScheduleRow | None:
        with self._db.read() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        return _row_to_schedule(row) if row is not None else None

    def list(self) -> builtins.list[ScheduleRow]:
        with self._db.read() as conn:
            rows = conn.execute("SELECT * FROM schedules ORDER BY id").fetchall()
        return [_row_to_schedule(row) for row in rows]

    def due(self, now: datetime) -> builtins.list[ScheduleRow]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules WHERE enabled = 1 AND next_run_at <= ? "
                "ORDER BY next_run_at, id",
                (format_utc(now),),
            ).fetchall()
        return [_row_to_schedule(row) for row in rows]

    def insert(
        self,
        *,
        spec: ScheduleSpec,
        owner: str,
        next_run_at: datetime,
        now: datetime,
    ) -> None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            conn.execute(
                "INSERT INTO schedules "
                "(id, owner, job_type, payload_json, kind, interval_seconds, cron_expr, "
                "timezone, misfire_policy, grace_seconds, enabled, next_run_at, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    spec.id,
                    owner,
                    spec.job_type,
                    canonical_payload_json(spec.payload),
                    spec.kind,
                    spec.interval_seconds,
                    spec.cron,
                    spec.timezone,
                    spec.misfire_policy,
                    spec.grace_seconds,
                    1 if spec.enabled else 0,
                    format_utc(next_run_at),
                    now_s,
                    now_s,
                ),
            )

    def update_definition(
        self,
        schedule_id: str,
        *,
        spec: ScheduleSpec,
        owner: str,
        next_run_at: datetime | None,
        now: datetime,
    ) -> None:
        """Update definition fields; preserve enabled and runtime fields.

        next_run_at is only changed when provided (i.e. the definition really changed).
        """
        sets = [
            "owner = ?",
            "job_type = ?",
            "payload_json = ?",
            "kind = ?",
            "interval_seconds = ?",
            "cron_expr = ?",
            "timezone = ?",
            "misfire_policy = ?",
            "grace_seconds = ?",
            "updated_at = ?",
        ]
        params: list[object] = [
            owner,
            spec.job_type,
            canonical_payload_json(spec.payload),
            spec.kind,
            spec.interval_seconds,
            spec.cron,
            spec.timezone,
            spec.misfire_policy,
            spec.grace_seconds,
            format_utc(now),
        ]
        if next_run_at is not None:
            sets.append("next_run_at = ?")
            params.append(format_utc(next_run_at))
        params.append(schedule_id)
        with self._db.write() as conn:
            conn.execute(f"UPDATE schedules SET {', '.join(sets)} WHERE id = ?", params)

    def set_enabled(self, schedule_id: str, enabled: bool, *, now: datetime) -> bool:
        with self._db.write() as conn:
            cursor = conn.execute(
                "UPDATE schedules SET enabled = ?, updated_at = ? WHERE id = ?",
                (1 if enabled else 0, format_utc(now), schedule_id),
            )
            return cursor.rowcount == 1

    def reschedule(self, schedule_id: str, next_run_at: datetime, *, now: datetime) -> bool:
        with self._db.write() as conn:
            cursor = conn.execute(
                "UPDATE schedules SET next_run_at = ?, updated_at = ? WHERE id = ?",
                (format_utc(next_run_at), format_utc(now), schedule_id),
            )
            return cursor.rowcount == 1

    def disable_orphan_modules(self, enabled_modules: Sequence[str], *, now: datetime) -> int:
        """Disable schedules owned by modules that are no longer enabled."""
        now_s = format_utc(now)
        enabled_owners = [f"module:{name}" for name in enabled_modules]
        with self._db.write() as conn:
            if enabled_owners:
                placeholders = ", ".join("?" for _ in enabled_owners)
                cursor = conn.execute(
                    "UPDATE schedules SET enabled = 0, updated_at = ? "
                    "WHERE enabled = 1 AND owner LIKE 'module:%' "
                    f"AND owner NOT IN ({placeholders})",
                    (now_s, *enabled_owners),
                )
            else:
                cursor = conn.execute(
                    "UPDATE schedules SET enabled = 0, updated_at = ? "
                    "WHERE enabled = 1 AND owner LIKE 'module:%'",
                    (now_s,),
                )
            return int(cursor.rowcount)
