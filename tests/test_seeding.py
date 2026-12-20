from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from radar.core.contracts import ScheduleSpec
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.jitter import deterministic_jitter
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.scheduler.cron import next_cron
from radar.core.scheduler.seeding import SeedReport, seed_schedules

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)


def _cron_spec(payload: dict[str, object] | None = None) -> ScheduleSpec:
    return ScheduleSpec(
        id="brief.daily",
        job_type="test.job",
        kind="cron",
        cron="0 7 * * *",
        timezone="Europe/Moscow",
        payload=payload or {"limit": 5},
    )


def test_seed_creates_schedule(database: Database) -> None:
    repo = SchedulesRepo(database)
    report = seed_schedules(database, [("core", _cron_spec())], T0)
    assert report == SeedReport(created=1, updated=0, unchanged=0)

    schedule = repo.get("brief.daily")
    assert schedule is not None
    assert schedule.owner == "core"
    assert schedule.enabled is True
    assert schedule.cron_expr == "0 7 * * *"
    assert schedule.payload_json == '{"limit":5}'
    assert schedule.next_run_at == next_cron("0 7 * * *", "Europe/Moscow", T0)
    assert schedule.last_run_at is None


def test_seed_unchanged_preserves_enabled_and_next_run(database: Database) -> None:
    repo = SchedulesRepo(database)
    spec = _cron_spec()
    seed_schedules(database, [("core", spec)], T0)
    initial = repo.get(spec.id)
    assert initial is not None

    # User disables schedule and its next_run_at was advanced by ticks.
    assert repo.set_enabled(spec.id, False, now=T0 + timedelta(minutes=1))
    custom_next = T0 + timedelta(hours=3)
    with database.write() as conn:
        conn.execute(
            "UPDATE schedules SET next_run_at = ? WHERE id = ?",
            ("2026-12-20T10:00:00.000000Z", spec.id),
        )

    report = seed_schedules(database, [("core", spec)], T0 + timedelta(hours=1))
    assert report == SeedReport(created=0, updated=0, unchanged=1)
    unchanged = repo.get(spec.id)
    assert unchanged is not None
    assert unchanged.enabled is False
    assert unchanged.next_run_at == custom_next


def test_seed_changed_definition_updates_and_recomputes_next_run(database: Database) -> None:
    repo = SchedulesRepo(database)
    seed_schedules(database, [("core", _cron_spec())], T0)
    assert repo.set_enabled("brief.daily", False, now=T0)

    changed = _cron_spec(payload={"limit": 9})
    later = T0 + timedelta(hours=2)
    report = seed_schedules(database, [("core", changed)], later)
    assert report == SeedReport(created=0, updated=1, unchanged=0)
    schedule = repo.get("brief.daily")
    assert schedule is not None
    assert schedule.payload_json == '{"limit":9}'
    assert schedule.enabled is False  # preserved
    assert schedule.next_run_at == next_cron("0 7 * * *", "Europe/Moscow", later)


def test_seed_interval_schedule_uses_jitter(database: Database) -> None:
    spec = ScheduleSpec(
        id="every.thirty",
        job_type="test.job",
        kind="interval",
        interval_seconds=1800,
        timezone="UTC",
    )
    report = seed_schedules(database, [("core", spec)], T0)
    assert report.created == 1
    schedule = SchedulesRepo(database).get(spec.id)
    assert schedule is not None
    expected = T0 + timedelta(seconds=deterministic_jitter("every.thirty", 180))
    assert schedule.next_run_at == expected


def test_seed_conflicting_owner_raises(database: Database) -> None:
    seed_schedules(database, [("core", _cron_spec())], T0)
    with pytest.raises(ConfigError, match="already owned"):
        seed_schedules(database, [("module:other", _cron_spec())], T0)


def test_seed_multiple_entries_counts(database: Database) -> None:
    first = _cron_spec()
    second = ScheduleSpec(
        id="other.cron",
        job_type="test.job",
        kind="cron",
        cron="*/15 * * * *",
        timezone="UTC",
    )
    entries = [("core", first), ("core", second)]
    report = seed_schedules(database, entries, T0)
    assert report == SeedReport(created=2, updated=0, unchanged=0)
    again = seed_schedules(database, entries, T0 + timedelta(hours=1))
    assert again == SeedReport(created=0, updated=0, unchanged=2)
