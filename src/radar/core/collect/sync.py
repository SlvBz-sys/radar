"""Manual sources sync: config/sources.yaml -> sources table + source.poll schedules."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from radar.core.collect.config import (
    SourceConfig,
    SourcesFile,
    load_sources_file,
    source_options,
)
from radar.core.collect.fetch import FETCH_SOURCE_JOB_TYPE, source_poll_schedule_id
from radar.core.config import Settings
from radar.core.contracts import ScheduleSpec
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.jitter import deterministic_jitter
from radar.core.repositories.schedules import SchedulesRepo, canonical_payload_json
from radar.core.repositories.sources import SourceRow, SourcesRepo
from radar.core.scheduler.cron import initial_next_run
from radar.core.timeutil import format_utc, now_utc


@dataclass(frozen=True, slots=True)
class SyncReport:
    created: int = 0
    updated: int = 0
    disabled: int = 0
    unchanged: int = 0


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _source_schedule_spec(settings: Settings, source: SourceConfig) -> ScheduleSpec:
    return ScheduleSpec(
        id=source_poll_schedule_id(source.id),
        job_type=FETCH_SOURCE_JOB_TYPE,
        payload={"source_id": source.id},
        kind="interval",
        interval_seconds=source.poll_interval_seconds,
        timezone=settings.timezone,
        misfire_policy="coalesce",
        grace_seconds=300,
        enabled=source.enabled,
    )


def _schedule_definition_changed(
    row: sqlite3.Row,
    spec: ScheduleSpec,
    payload_json: str,
) -> bool:
    return (
        str(row["owner"]) != "core"
        or str(row["job_type"]) != spec.job_type
        or str(row["payload_json"]) != payload_json
        or str(row["kind"]) != "interval"
        or row["interval_seconds"] is None
        or int(row["interval_seconds"]) != spec.interval_seconds
        or row["cron_expr"] is not None
        or str(row["timezone"]) != spec.timezone
        or str(row["misfire_policy"]) != spec.misfire_policy
        or int(row["grace_seconds"]) != spec.grace_seconds
    )


def sync_sources(
    settings: Settings,
    db: Database,
    *,
    now: datetime | None = None,
) -> SyncReport:
    """Validate the legacy YAML file and apply it transactionally (seed/export helper)."""
    parsed = load_sources_file(settings.sources_file)
    return apply_sources_snapshot(settings, db, parsed, now=now)


def apply_sources_snapshot(
    settings: Settings,
    db: Database,
    parsed: SourcesFile,
    *,
    now: datetime | None = None,
) -> SyncReport:
    """Apply an already validated sources snapshot transactionally.

    - New sources are inserted; schedules are created with now + deterministic jitter.
    - Changes to adapter/endpoint/poll_interval reset etag/last_modified/cursor/failures.
    - Re-enabling a disabled source resets failures and reschedules the next poll.
    - Sources removed from the snapshot are kept (disabled) together with their raw items.
    - The whole apply is one transaction.
    """
    now_dt = now if now is not None else now_utc()
    now_s = format_utc(now_dt)
    created = updated = disabled = unchanged = 0

    with db.write() as conn:
        existing_sources = {
            str(row["id"]): row for row in conn.execute("SELECT * FROM sources").fetchall()
        }
        existing_schedules = {
            str(row["id"]): row
            for row in conn.execute(
                "SELECT * FROM schedules WHERE id LIKE 'source.poll:%'"
            ).fetchall()
        }
        configured_ids = {source.id for source in parsed.sources}
        configured_schedule_ids = {source_poll_schedule_id(source.id) for source in parsed.sources}

        for source in parsed.sources:
            spec = _source_schedule_spec(settings, source)
            schedule_payload = canonical_payload_json(spec.payload)
            endpoint = str(source.endpoint)
            options_json = _canonical_json(source_options(source))
            tags_json = json.dumps(source.tags, ensure_ascii=False, separators=(",", ":"))
            interval = source.poll_interval_seconds
            existing = existing_sources.get(source.id)
            reset_schedule = False

            if existing is None:
                conn.execute(
                    "INSERT INTO sources "
                    "(id, title, adapter, endpoint, poll_interval_seconds, tags_json, "
                    "options_json, enabled, etag, last_modified, cursor_json, "
                    "consecutive_failures, status, last_error, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, '{}', 0, ?, NULL, ?, ?)",
                    (
                        source.id,
                        source.title,
                        source.adapter,
                        endpoint,
                        interval,
                        tags_json,
                        options_json,
                        1 if source.enabled else 0,
                        "ok" if source.enabled else "disabled",
                        now_s,
                        now_s,
                    ),
                )
                created += 1
                reset_schedule = True
            else:
                old_adapter = str(existing["adapter"])
                old_endpoint = str(existing["endpoint"])
                old_interval = int(existing["poll_interval_seconds"])
                old_enabled = bool(existing["enabled"])
                old_status = str(existing["status"])
                old_etag = existing["etag"]
                old_last_modified = existing["last_modified"]
                old_cursor_json = str(existing["cursor_json"])
                old_failures = int(existing["consecutive_failures"])
                old_last_error = existing["last_error"]

                reset_needed = (
                    old_adapter != source.adapter
                    or old_endpoint != endpoint
                    or old_interval != interval
                )
                was_disabled = (not old_enabled) or old_status == "disabled"
                metadata_changed = (
                    str(existing["title"]) != source.title
                    or str(existing["tags_json"]) != tags_json
                    or str(existing["options_json"]) != options_json
                )

                new_etag = old_etag
                new_last_modified = old_last_modified
                new_cursor_json = old_cursor_json
                new_failures = old_failures
                new_last_error = old_last_error
                new_status = old_status
                new_enabled = 1 if source.enabled else 0
                changed = metadata_changed or old_enabled != bool(source.enabled)

                if not source.enabled:
                    new_status = "disabled"
                    if old_status != "disabled":
                        changed = True
                    if reset_needed:
                        new_etag = None
                        new_last_modified = None
                        new_cursor_json = "{}"
                        new_failures = 0
                        new_last_error = None
                        changed = True
                        reset_schedule = True
                elif reset_needed:
                    new_status = "ok"
                    new_etag = None
                    new_last_modified = None
                    new_cursor_json = "{}"
                    new_failures = 0
                    new_last_error = None
                    changed = True
                    reset_schedule = True
                elif was_disabled:
                    new_status = "ok"
                    new_failures = 0
                    new_last_error = None
                    changed = True
                    reset_schedule = True

                if changed:
                    conn.execute(
                        "UPDATE sources SET title = ?, adapter = ?, endpoint = ?, "
                        "poll_interval_seconds = ?, tags_json = ?, options_json = ?, "
                        "enabled = ?, etag = ?, last_modified = ?, cursor_json = ?, "
                        "consecutive_failures = ?, status = ?, last_error = ?, updated_at = ? "
                        "WHERE id = ?",
                        (
                            source.title,
                            source.adapter,
                            endpoint,
                            interval,
                            tags_json,
                            options_json,
                            new_enabled,
                            new_etag,
                            new_last_modified,
                            new_cursor_json,
                            new_failures,
                            new_status,
                            new_last_error,
                            now_s,
                            source.id,
                        ),
                    )
                    updated += 1
                else:
                    unchanged += 1

            schedule_row = existing_schedules.get(spec.id)
            if schedule_row is None:
                conn.execute(
                    "INSERT INTO schedules "
                    "(id, owner, job_type, payload_json, kind, interval_seconds, cron_expr, "
                    "timezone, misfire_policy, grace_seconds, enabled, next_run_at, "
                    "created_at, updated_at) "
                    "VALUES (?, 'core', ?, ?, 'interval', ?, NULL, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        spec.id,
                        spec.job_type,
                        schedule_payload,
                        spec.interval_seconds,
                        spec.timezone,
                        spec.misfire_policy,
                        spec.grace_seconds,
                        1 if source.enabled else 0,
                        format_utc(initial_next_run(spec, now_dt)),
                        now_s,
                        now_s,
                    ),
                )
            else:
                owner = str(schedule_row["owner"])
                if owner != "core":
                    raise ConfigError(
                        f"Schedule {spec.id!r} is already owned by {owner!r}, not 'core'"
                    )
                definition_changed = _schedule_definition_changed(
                    schedule_row, spec, schedule_payload
                )
                schedule_enabled = bool(schedule_row["enabled"])
                if definition_changed or reset_schedule:
                    conn.execute(
                        "UPDATE schedules SET owner = 'core', job_type = ?, payload_json = ?, "
                        "kind = 'interval', interval_seconds = ?, cron_expr = NULL, "
                        "timezone = ?, misfire_policy = ?, grace_seconds = ?, enabled = ?, "
                        "next_run_at = ?, updated_at = ? WHERE id = ?",
                        (
                            spec.job_type,
                            schedule_payload,
                            spec.interval_seconds,
                            spec.timezone,
                            spec.misfire_policy,
                            spec.grace_seconds,
                            1 if source.enabled else 0,
                            format_utc(initial_next_run(spec, now_dt)),
                            now_s,
                            spec.id,
                        ),
                    )
                elif schedule_enabled != source.enabled:
                    conn.execute(
                        "UPDATE schedules SET enabled = ?, updated_at = ? WHERE id = ?",
                        (1 if source.enabled else 0, now_s, spec.id),
                    )

        for source_id, row in existing_sources.items():
            if source_id in configured_ids:
                continue
            if bool(row["enabled"]) or str(row["status"]) != "disabled":
                conn.execute(
                    "UPDATE sources SET enabled = 0, status = 'disabled', updated_at = ? "
                    "WHERE id = ?",
                    (now_s, source_id),
                )
                disabled += 1

        for schedule_id, row in existing_schedules.items():
            if schedule_id in configured_schedule_ids:
                continue
            if bool(row["enabled"]):
                conn.execute(
                    "UPDATE schedules SET enabled = 0, updated_at = ? WHERE id = ?",
                    (now_s, schedule_id),
                )

    return SyncReport(
        created=created,
        updated=updated,
        disabled=disabled,
        unchanged=unchanged,
    )


def enable_source(
    db: Database,
    source_id: str,
    *,
    now: datetime | None = None,
) -> SourceRow | None:
    """Manually recover a source (also used after a permanent dead state).

    Resets failures/status and re-enables its poll schedule at now + deterministic jitter.
    """
    now_dt = now if now is not None else now_utc()
    row = SourcesRepo(db).enable_source(source_id, now=now_dt)
    if row is None:
        return None

    schedules = SchedulesRepo(db)
    schedule_id = source_poll_schedule_id(source_id)
    schedule = schedules.get(schedule_id)
    if schedule is not None:
        interval = schedule.interval_seconds or row.poll_interval_seconds
        offset = deterministic_jitter(schedule_id, int(interval * 0.1))
        schedules.set_enabled(schedule_id, True, now=now_dt)
        schedules.reschedule(schedule_id, now_dt + timedelta(seconds=offset), now=now_dt)
    return row
