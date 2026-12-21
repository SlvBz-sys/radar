"""Job queue repository: enqueue, lease-based claim, retries, progress, cancellation."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, cast

from radar.core.db import Database
from radar.core.errors import DatabaseError
from radar.core.timeutil import format_utc, now_utc, parse_utc

JobStatus = Literal["queued", "running", "done", "dead", "cancelled"]
JOB_STATUSES: tuple[JobStatus, ...] = ("queued", "running", "done", "dead", "cancelled")

MAX_ERROR_LENGTH = 500


def clean_error(error: str) -> str:
    """Trim an error message to the storage limit; never leave it empty."""
    text = error.strip()
    if not text:
        return "unknown error"
    return text[:MAX_ERROR_LENGTH]


def _parse_status(value: object) -> JobStatus:
    text = str(value)
    if text not in JOB_STATUSES:
        raise DatabaseError(f"Unknown job status in database: {text!r}")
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


def _optional_json_object(value: object, field_name: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise DatabaseError(f"Expected JSON text in {field_name}, got {value!r}")
    try:
        parsed: object = json.loads(value)
    except json.JSONDecodeError as exc:
        raise DatabaseError(f"Invalid JSON in {field_name}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise DatabaseError(f"Expected JSON object in {field_name}")
    return cast(dict[str, Any], parsed)


@dataclass(frozen=True, slots=True)
class JobRow:
    id: int
    type: str
    payload_json: str
    status: JobStatus
    priority: int
    run_after: datetime
    attempts: int
    max_attempts: int
    idempotency_key: str | None
    locked_by: str | None
    locked_at: datetime | None
    lease_until: datetime | None
    last_error: str | None
    progress: dict[str, Any] | None
    cancel_requested_at: datetime | None
    cancel_reason: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    def payload(self) -> dict[str, Any]:
        parsed: object = json.loads(self.payload_json)
        if not isinstance(parsed, dict):
            raise DatabaseError(f"Job {self.id} payload is not a JSON object")
        return cast(dict[str, Any], parsed)

    def as_dict(self) -> dict[str, object]:
        def opt_time(value: datetime | None) -> str | None:
            return format_utc(value) if value is not None else None

        return {
            "id": self.id,
            "type": self.type,
            "status": self.status,
            "priority": self.priority,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "payload": self.payload(),
            "idempotency_key": self.idempotency_key,
            "run_after": format_utc(self.run_after),
            "created_at": format_utc(self.created_at),
            "started_at": opt_time(self.started_at),
            "finished_at": opt_time(self.finished_at),
            "locked_by": self.locked_by,
            "locked_at": opt_time(self.locked_at),
            "lease_until": opt_time(self.lease_until),
            "last_error": self.last_error,
            "progress": self.progress,
            "cancel_requested_at": opt_time(self.cancel_requested_at),
            "cancel_reason": self.cancel_reason,
        }


@dataclass(frozen=True, slots=True)
class JobsSummary:
    queued: int
    running: int
    expired_leases: int
    dead_24h: int


def _row_to_job(row: sqlite3.Row) -> JobRow:
    return JobRow(
        id=int(row["id"]),
        type=str(row["type"]),
        payload_json=str(row["payload_json"]),
        status=_parse_status(row["status"]),
        priority=int(row["priority"]),
        run_after=_required_time(row["run_after"], "run_after"),
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        idempotency_key=cast(str | None, row["idempotency_key"]),
        locked_by=cast(str | None, row["locked_by"]),
        locked_at=_optional_time(row["locked_at"], "locked_at"),
        lease_until=_optional_time(row["lease_until"], "lease_until"),
        last_error=cast(str | None, row["last_error"]),
        progress=_optional_json_object(row["progress_json"], "progress_json"),
        cancel_requested_at=_optional_time(row["cancel_requested_at"], "cancel_requested_at"),
        cancel_reason=cast(str | None, row["cancel_reason"]),
        created_at=_required_time(row["created_at"], "created_at"),
        started_at=_optional_time(row["started_at"], "started_at"),
        finished_at=_optional_time(row["finished_at"], "finished_at"),
    )


class JobsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def enqueue(
        self,
        *,
        type: str,
        payload: Mapping[str, Any] | None = None,
        priority: int = 0,
        run_after: datetime,
        max_attempts: int = 3,
        idempotency_key: str | None = None,
        now: datetime | None = None,
    ) -> int | None:
        """Insert a queued job; return its id, or None if idempotency_key already exists."""
        created_at = format_utc(now if now is not None else now_utc())
        payload_json = json.dumps(
            dict(payload) if payload is not None else {},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        with self._db.write() as conn:
            row = conn.execute(
                "INSERT OR IGNORE INTO jobs "
                "(type, payload_json, status, priority, run_after, max_attempts, "
                "idempotency_key, created_at) "
                "VALUES (?, ?, 'queued', ?, ?, ?, ?, ?) RETURNING id",
                (
                    type,
                    payload_json,
                    priority,
                    format_utc(run_after),
                    max_attempts,
                    idempotency_key,
                    created_at,
                ),
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def get(self, job_id: int) -> JobRow | None:
        with self._db.read() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row is not None else None

    def list(
        self,
        *,
        status: str | None = None,
        type_name: str | None = None,
        limit: int = 20,
    ) -> list[JobRow]:
        clauses: list[str] = []
        params: list[object] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if type_name is not None:
            clauses.append("type = ?")
            params.append(type_name)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        bounded_limit = max(1, min(limit, 1000))
        params.append(bounded_limit)
        with self._db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs{where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
        return [_row_to_job(row) for row in rows]

    def claim_next(
        self,
        *,
        types: Sequence[str],
        timeouts: Mapping[str, int],
        worker_id: str,
        now: datetime,
    ) -> JobRow | None:
        if not types:
            return None
        placeholders = ", ".join("?" for _ in types)
        now_s = format_utc(now)
        with self._db.write() as conn:
            candidate = conn.execute(
                f"SELECT id, type FROM jobs "
                f"WHERE status = 'queued' AND run_after <= ? AND type IN ({placeholders}) "
                f"ORDER BY priority DESC, run_after, id LIMIT 1",
                (now_s, *types),
            ).fetchone()
            if candidate is None:
                return None
            job_type = str(candidate["type"])
            timeout_seconds = timeouts.get(job_type)
            if timeout_seconds is None or timeout_seconds <= 0:
                raise DatabaseError(f"Missing timeout_seconds for job type {job_type!r}")
            lease_until = format_utc(now + timedelta(seconds=timeout_seconds))
            updated = conn.execute(
                "UPDATE jobs SET status = 'running', locked_by = ?, locked_at = ?, "
                "lease_until = ?, attempts = attempts + 1, "
                "started_at = COALESCE(started_at, ?) "
                "WHERE id = ? AND status = 'queued' RETURNING *",
                (worker_id, now_s, lease_until, now_s, int(candidate["id"])),
            ).fetchone()
        return _row_to_job(updated) if updated is not None else None

    def mark_done(self, job_id: int, *, now: datetime) -> None:
        with self._db.write() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'done', finished_at = ?, last_error = NULL, "
                "locked_by = NULL, locked_at = NULL, lease_until = NULL, "
                "cancel_requested_at = NULL, cancel_reason = NULL "
                "WHERE id = ? AND status = 'running'",
                (format_utc(now), job_id),
            )

    def mark_dead(self, job_id: int, *, error: str, now: datetime) -> None:
        with self._db.write() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'dead', finished_at = ?, last_error = ?, "
                "locked_by = NULL, locked_at = NULL, lease_until = NULL, progress_json = NULL "
                "WHERE id = ? AND status = 'running'",
                (format_utc(now), clean_error(error), job_id),
            )

    def retry(
        self,
        job_id: int,
        *,
        run_after: datetime,
        error: str,
        now: datetime,
    ) -> None:
        del now  # kept in the signature for symmetry and future audit fields
        with self._db.write() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'queued', run_after = ?, last_error = ?, "
                "locked_by = NULL, locked_at = NULL, lease_until = NULL, "
                "progress_json = NULL, finished_at = NULL, "
                "cancel_requested_at = NULL, cancel_reason = NULL "
                "WHERE id = ? AND status = 'running'",
                (format_utc(run_after), clean_error(error), job_id),
            )

    def mark_cancelled(self, job_id: int, *, reason: str, now: datetime) -> None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'cancelled', cancel_reason = ?, finished_at = ?, "
                "cancel_requested_at = COALESCE(cancel_requested_at, ?), "
                "locked_by = NULL, locked_at = NULL, lease_until = NULL, progress_json = NULL "
                "WHERE id = ? AND status IN ('queued', 'running')",
                (clean_error(reason), now_s, now_s, job_id),
            )

    def requeue_interrupted(self, job_id: int, *, now: datetime) -> None:
        """Return a running job to queued after graceful shutdown (refund the attempt)."""
        with self._db.write() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'queued', "
                "attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END, "
                "run_after = ?, locked_by = NULL, locked_at = NULL, lease_until = NULL, "
                "progress_json = NULL, finished_at = NULL, "
                "cancel_requested_at = NULL, cancel_reason = NULL "
                "WHERE id = ? AND status = 'running'",
                (format_utc(now), job_id),
            )

    def cancel(self, job_id: int, *, reason: str, now: datetime) -> JobRow | None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            status = _parse_status(row["status"])
            clean_reason = clean_error(reason)
            if status == "queued":
                conn.execute(
                    "UPDATE jobs SET status = 'cancelled', cancel_reason = ?, finished_at = ?, "
                    "progress_json = NULL WHERE id = ? AND status = 'queued'",
                    (clean_reason, now_s, job_id),
                )
            elif status == "running":
                conn.execute(
                    "UPDATE jobs SET cancel_requested_at = COALESCE(cancel_requested_at, ?), "
                    "cancel_reason = COALESCE(cancel_reason, ?) "
                    "WHERE id = ? AND status = 'running'",
                    (now_s, clean_reason, job_id),
                )
            updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(updated) if updated is not None else None

    def cancel_requests(self, worker_id: str) -> dict[int, str]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT id, cancel_reason FROM jobs WHERE status = 'running' AND locked_by = ? "
                "AND cancel_requested_at IS NOT NULL",
                (worker_id,),
            ).fetchall()
        return {int(row["id"]): str(row["cancel_reason"] or "cancelled by user") for row in rows}

    def set_progress(
        self,
        job_id: int,
        *,
        percent: int | None = None,
        message: str | None = None,
        now: datetime,
    ) -> None:
        if percent is not None and not 0 <= percent <= 100:
            raise ValueError("progress percent must be between 0 and 100")
        clean_message = message[:500] if message is not None else None
        payload = json.dumps(
            {
                "percent": percent,
                "message": clean_message,
                "updated_at": format_utc(now),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with self._db.write() as conn:
            conn.execute(
                "UPDATE jobs SET progress_json = ? WHERE id = ? AND status = 'running'",
                (payload, job_id),
            )

    def recover_worker_jobs(self, worker_id: str, *, now: datetime) -> int:
        now_s = format_utc(now)
        affected = 0
        with self._db.write() as conn:
            rows = conn.execute(
                "SELECT id, attempts, max_attempts FROM jobs "
                "WHERE status = 'running' AND locked_by = ?",
                (worker_id,),
            ).fetchall()
            for row in rows:
                job_id = int(row["id"])
                if int(row["attempts"]) >= int(row["max_attempts"]):
                    conn.execute(
                        "UPDATE jobs SET status = 'dead', finished_at = ?, "
                        "last_error = ?, locked_by = NULL, locked_at = NULL, "
                        "lease_until = NULL, progress_json = NULL WHERE id = ?",
                        (now_s, "worker restarted after final attempt", job_id),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET status = 'queued', run_after = ?, locked_by = NULL, "
                        "locked_at = NULL, lease_until = NULL, progress_json = NULL, "
                        "finished_at = NULL, cancel_requested_at = NULL, cancel_reason = NULL "
                        "WHERE id = ?",
                        (now_s, job_id),
                    )
                affected += 1
        return affected

    def reap_expired(self, *, now: datetime) -> int:
        now_s = format_utc(now)
        affected = 0
        with self._db.write() as conn:
            rows = conn.execute(
                "SELECT id, attempts, max_attempts FROM jobs "
                "WHERE status = 'running' AND lease_until IS NOT NULL AND lease_until <= ?",
                (now_s,),
            ).fetchall()
            for row in rows:
                job_id = int(row["id"])
                if int(row["attempts"]) >= int(row["max_attempts"]):
                    conn.execute(
                        "UPDATE jobs SET status = 'dead', finished_at = ?, "
                        "last_error = ?, locked_by = NULL, locked_at = NULL, "
                        "lease_until = NULL, progress_json = NULL WHERE id = ?",
                        (now_s, "lease expired after final attempt", job_id),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET status = 'queued', run_after = ?, "
                        "last_error = ?, locked_by = NULL, locked_at = NULL, "
                        "lease_until = NULL, progress_json = NULL, finished_at = NULL "
                        "WHERE id = ?",
                        (now_s, "lease expired", job_id),
                    )
                affected += 1
        return affected

    def manual_retry(self, job_id: int, *, now: datetime) -> bool:
        with self._db.write() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status = 'queued', attempts = 0, run_after = ?, "
                "last_error = NULL, progress_json = NULL, finished_at = NULL, "
                "started_at = NULL, locked_by = NULL, locked_at = NULL, lease_until = NULL, "
                "cancel_requested_at = NULL, cancel_reason = NULL "
                "WHERE id = ? AND status IN ('dead', 'cancelled')",
                (format_utc(now), job_id),
            )
            return cursor.rowcount == 1

    def cancel_unknown_types(self, known_types: Sequence[str], *, now: datetime) -> int:
        """Cancel queued jobs whose handler type is no longer registered."""
        now_s = format_utc(now)
        reason = "handler not registered"
        with self._db.write() as conn:
            if known_types:
                placeholders = ", ".join("?" for _ in known_types)
                cursor = conn.execute(
                    "UPDATE jobs SET status = 'cancelled', cancel_reason = ?, "
                    "finished_at = ?, progress_json = NULL "
                    f"WHERE status = 'queued' AND type NOT IN ({placeholders})",
                    (reason, now_s, *known_types),
                )
            else:
                cursor = conn.execute(
                    "UPDATE jobs SET status = 'cancelled', cancel_reason = ?, "
                    "finished_at = ?, progress_json = NULL WHERE status = 'queued'",
                    (reason, now_s),
                )
            return int(cursor.rowcount)

    def purge_finished(self, *, statuses: Sequence[JobStatus], before: datetime) -> int:
        """Delete finished journal jobs in the given terminal statuses older than ``before``."""
        if not statuses:
            return 0
        for status in statuses:
            if status not in ("done", "dead", "cancelled"):
                raise ValueError(f"Cannot purge jobs in status {status!r}")
        placeholders = ", ".join("?" for _ in statuses)
        with self._db.write() as conn:
            cursor = conn.execute(
                f"DELETE FROM jobs WHERE status IN ({placeholders}) "
                "AND finished_at IS NOT NULL AND finished_at < ?",
                (*statuses, format_utc(before)),
            )
            return int(cursor.rowcount)

    def summary(self, *, now: datetime) -> JobsSummary:
        now_s = format_utc(now)
        since_s = format_utc(now - timedelta(days=1))
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END), 0) AS queued, "
                "COALESCE(SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END), 0) AS running, "
                "COALESCE(SUM(CASE WHEN status = 'running' AND lease_until IS NOT NULL "
                "AND lease_until <= ? THEN 1 ELSE 0 END), 0) AS expired_leases, "
                "COALESCE(SUM(CASE WHEN status = 'dead' AND finished_at IS NOT NULL "
                "AND finished_at >= ? THEN 1 ELSE 0 END), 0) AS dead_24h "
                "FROM jobs",
                (now_s, since_s),
            ).fetchone()
        if row is None:
            return JobsSummary(0, 0, 0, 0)
        return JobsSummary(
            queued=int(row["queued"]),
            running=int(row["running"]),
            expired_leases=int(row["expired_leases"]),
            dead_24h=int(row["dead_24h"]),
        )
