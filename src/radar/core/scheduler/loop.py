"""Scheduler tick logic and the asyncio loop used by ``radar serve``."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from radar.core.clock import Clock
from radar.core.constants import HEARTBEAT_KEY
from radar.core.contracts import HandlerSpec
from radar.core.db import Database
from radar.core.logging import get_logger
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.schedules import ScheduleRow, SchedulesRepo
from radar.core.scheduler.cron import next_cron, next_interval_after
from radar.core.timeutil import format_utc


class SchedulerRegistry(Protocol):
    def get(self, type_name: str) -> HandlerSpec | None: ...


@dataclass(frozen=True, slots=True)
class TickPlan:
    enqueue: bool
    slot: datetime
    next_run_at: datetime


def plan_tick(schedule: ScheduleRow, now: datetime) -> TickPlan:
    """Decide whether a due schedule enqueues a job and compute its next slot."""
    slot = schedule.next_run_at
    if now < slot:
        return TickPlan(enqueue=False, slot=slot, next_run_at=slot)

    late_seconds = (now - slot).total_seconds()
    enqueue = not (schedule.misfire_policy == "skip" and late_seconds > schedule.grace_seconds)

    if schedule.kind == "interval":
        if schedule.interval_seconds is None:
            raise ValueError(f"Interval schedule {schedule.id!r} has no interval_seconds")
        next_run_at = next_interval_after(schedule.interval_seconds, slot, now)
    else:
        if schedule.cron_expr is None:
            raise ValueError(f"Cron schedule {schedule.id!r} has no cron_expr")
        next_run_at = next_cron(schedule.cron_expr, schedule.timezone, now)

    return TickPlan(enqueue=enqueue, slot=slot, next_run_at=next_run_at)


class SchedulerLoop:
    def __init__(
        self,
        *,
        db: Database,
        clock: Clock,
        registry: SchedulerRegistry,
        tick_seconds: float,
    ) -> None:
        self._db = db
        self._clock = clock
        self._registry = registry
        self._tick_seconds = tick_seconds
        self._schedules = SchedulesRepo(db)
        self._kv = KvRepo(db)
        self._log = get_logger("scheduler")

    @property
    def tick_seconds(self) -> float:
        return self._tick_seconds

    def tick(self, now: datetime | None = None) -> int:
        """Process all due schedules atomically per schedule, update heartbeat.

        Returns the number of jobs actually inserted (idempotency conflicts are not counted).
        """
        now_dt = now if now is not None else self._clock.now()
        enqueued = 0
        for schedule in self._schedules.due(now_dt):
            plan = plan_tick(schedule, now_dt)
            handler = self._registry.get(schedule.job_type)
            if plan.enqueue and handler is None:
                self._log.warning(
                    "schedule %s references unregistered job type %s",
                    schedule.id,
                    schedule.job_type,
                    extra={"event": "schedule_unknown_handler"},
                )
            if self._apply_tick(schedule, plan, handler, now_dt):
                enqueued += 1
        self._kv.set_json(HEARTBEAT_KEY, format_utc(now_dt), now=now_dt)
        return enqueued

    def _apply_tick(
        self,
        schedule: ScheduleRow,
        plan: TickPlan,
        handler: HandlerSpec | None,
        now: datetime,
    ) -> bool:
        now_s = format_utc(now)
        slot_s = format_utc(plan.slot)
        next_s = format_utc(plan.next_run_at)
        should_enqueue = plan.enqueue and handler is not None
        inserted = False

        with self._db.write() as conn:
            if should_enqueue and handler is not None:
                key = f"sched:{schedule.id}:{slot_s}"
                row = conn.execute(
                    "INSERT OR IGNORE INTO jobs "
                    "(type, payload_json, status, priority, run_after, max_attempts, "
                    "idempotency_key, created_at) "
                    "VALUES (?, ?, 'queued', ?, ?, ?, ?, ?) RETURNING id",
                    (
                        schedule.job_type,
                        schedule.payload_json,
                        handler.priority,
                        now_s,
                        handler.max_attempts,
                        key,
                        now_s,
                    ),
                ).fetchone()
                inserted = row is not None
                conn.execute(
                    "UPDATE schedules SET last_run_at = ?, last_enqueued_slot = ?, "
                    "next_run_at = ?, updated_at = ? WHERE id = ?",
                    (now_s, slot_s, next_s, now_s, schedule.id),
                )
            else:
                conn.execute(
                    "UPDATE schedules SET last_run_at = ?, next_run_at = ?, updated_at = ? "
                    "WHERE id = ?",
                    (now_s, next_s, now_s, schedule.id),
                )
        return inserted

    async def run(self, stop_event: asyncio.Event) -> None:
        """Tick forever until stop_event is set. Ticks never overlap."""
        while not stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:
                self._log.error(
                    "scheduler tick failed: %r",
                    exc,
                    extra={"event": "scheduler_tick_failed"},
                )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self._tick_seconds)
