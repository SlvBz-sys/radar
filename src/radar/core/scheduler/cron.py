"""Cron and interval next-run calculations. All inputs/outputs are aware UTC datetimes."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter

from radar.core.contracts import ScheduleSpec
from radar.core.jitter import deterministic_jitter


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")


def validate_cron(expr: str) -> None:
    if not croniter.is_valid(expr):
        raise ValueError(f"Invalid cron expression: {expr!r}")


def next_cron(expr: str, timezone: str, after: datetime) -> datetime:
    """Return the next cron occurrence strictly after ``after`` as aware UTC."""
    _require_aware(after, "after")
    validate_cron(expr)
    tz = ZoneInfo(timezone)
    local_after = after.astimezone(tz)
    iterator = croniter(expr, local_after)
    next_local = iterator.get_next(datetime)
    if not isinstance(next_local, datetime):
        raise ValueError(f"croniter did not return datetime for {expr!r}")
    if next_local.tzinfo is None:
        next_local = next_local.replace(tzinfo=tz)
    return next_local.astimezone(UTC)


def next_interval_after(interval_seconds: int, slot: datetime, now: datetime) -> datetime:
    """First slot of the cadence (slot + k*interval, k >= 1) strictly after now."""
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")
    _require_aware(slot, "slot")
    _require_aware(now, "now")
    if now < slot:
        return slot
    elapsed = (now - slot).total_seconds()
    steps = math.floor(elapsed / interval_seconds) + 1
    return slot + timedelta(seconds=steps * interval_seconds)


def initial_next_run(spec: ScheduleSpec, now: datetime) -> datetime:
    """Compute the first run time for a newly seeded schedule.

    Interval schedules are phase-shifted by a deterministic 0..10% jitter derived from the
    schedule id. Cron schedules start at the next cron occurrence.
    """
    _require_aware(now, "now")
    if spec.kind == "interval":
        if spec.interval_seconds is None:
            raise ValueError("interval schedule is missing interval_seconds")
        max_jitter = int(spec.interval_seconds * 0.1)
        offset = deterministic_jitter(spec.id, max_jitter)
        return now + timedelta(seconds=offset)
    if spec.cron is None:
        raise ValueError("cron schedule is missing cron expression")
    return next_cron(spec.cron, spec.timezone, now)
