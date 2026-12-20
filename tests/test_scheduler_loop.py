from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel

from radar.core.constants import HEARTBEAT_KEY
from radar.core.contracts import HandlerSpec, JobContext, ScheduleSpec
from radar.core.db import Database
from radar.core.jobs.registry import HandlerRegistry
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.schedules import ScheduleRow, SchedulesRepo
from radar.core.scheduler.loop import SchedulerLoop, plan_tick
from radar.core.timeutil import format_utc
from tests.helpers import FakeClock

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)


class EmptyPayload(BaseModel):
    pass


async def _noop(ctx: JobContext, payload: object) -> None:
    del ctx, payload


def _registry() -> HandlerRegistry:
    registry = HandlerRegistry()
    registry.register(
        HandlerSpec(
            type="test.job",
            payload_model=EmptyPayload,
            run=_noop,
            priority=7,
            max_attempts=2,
        )
    )
    return registry


def _insert(
    repo: SchedulesRepo,
    spec: ScheduleSpec,
    *,
    next_run_at: datetime = T0,
    owner: str = "core",
) -> None:
    repo.insert(
        spec=spec,
        owner=owner,
        next_run_at=next_run_at,
        now=next_run_at - timedelta(minutes=1),
    )


def _interval_spec(
    *,
    schedule_id: str = "test.interval",
    seconds: int = 300,
    misfire: str = "coalesce",
    grace: int = 300,
    payload: dict[str, object] | None = None,
) -> ScheduleSpec:
    return ScheduleSpec(
        id=schedule_id,
        job_type="test.job",
        kind="interval",
        interval_seconds=seconds,
        timezone="UTC",
        misfire_policy=misfire,  # type: ignore[arg-type]
        grace_seconds=grace,
        payload=payload or {},
    )


def test_plan_tick_coalesce_and_skip() -> None:
    schedule = ScheduleRow(
        id="test.interval",
        owner="core",
        job_type="test.job",
        payload_json="{}",
        kind="interval",
        interval_seconds=300,
        cron_expr=None,
        timezone="UTC",
        misfire_policy="coalesce",
        grace_seconds=60,
        enabled=True,
        next_run_at=T0,
        last_run_at=None,
        last_enqueued_slot=None,
        created_at=T0,
        updated_at=T0,
    )
    plan = plan_tick(schedule, T0 + timedelta(seconds=1000))
    assert plan.enqueue
    assert plan.slot == T0
    assert plan.next_run_at == T0 + timedelta(seconds=1200)

    before = plan_tick(schedule, T0 - timedelta(seconds=1))
    assert not before.enqueue
    assert before.next_run_at == T0

    skip = replace(schedule, misfire_policy="skip")
    assert plan_tick(skip, T0 + timedelta(seconds=30)).enqueue
    late = plan_tick(skip, T0 + timedelta(seconds=61))
    assert not late.enqueue
    assert late.next_run_at == T0 + timedelta(seconds=300)


def test_tick_enqueues_job_with_handler_metadata_and_advances(
    database: Database, schedules_repo: SchedulesRepo, kv_repo: KvRepo
) -> None:
    clock = FakeClock(T0)
    _insert(
        schedules_repo,
        _interval_spec(payload={"limit": 5}),
        next_run_at=T0,
    )
    loop = SchedulerLoop(db=database, clock=clock, registry=_registry(), tick_seconds=15)
    jobs_repo = JobsRepo(database)

    assert loop.tick() == 1
    jobs = jobs_repo.list()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.type == "test.job"
    assert job.status == "queued"
    assert job.priority == 7
    assert job.max_attempts == 2
    assert job.payload() == {"limit": 5}
    assert job.run_after == T0
    assert job.idempotency_key == f"sched:test.interval:{format_utc(T0)}"
    assert job.created_at == T0

    schedule = schedules_repo.get("test.interval")
    assert schedule is not None
    assert schedule.next_run_at == T0 + timedelta(seconds=300)
    assert schedule.last_run_at == T0
    assert schedule.last_enqueued_slot == T0
    assert kv_repo.get_json(HEARTBEAT_KEY) == format_utc(T0)

    # Nothing due at the same moment: no duplicate job, no overwrite of heartbeat issues.
    assert loop.tick() == 0
    assert len(jobs_repo.list()) == 1

    # Next slot fires exactly once.
    assert loop.tick(T0 + timedelta(seconds=300)) == 1
    assert len(jobs_repo.list()) == 2
    second = jobs_repo.list()[0]
    assert second.idempotency_key == (
        f"sched:test.interval:{format_utc(T0 + timedelta(seconds=300))}"
    )


def test_missed_interval_slots_are_coalesced(
    database: Database, schedules_repo: SchedulesRepo
) -> None:
    clock = FakeClock(T0 + timedelta(seconds=1000))
    _insert(schedules_repo, _interval_spec(seconds=300), next_run_at=T0)
    loop = SchedulerLoop(db=database, clock=clock, registry=_registry(), tick_seconds=15)
    jobs_repo = JobsRepo(database)

    assert loop.tick() == 1
    schedule = schedules_repo.get("test.interval")
    assert schedule is not None
    assert schedule.last_enqueued_slot == T0
    assert schedule.next_run_at == T0 + timedelta(seconds=1200)

    # A repeated tick at the same instant must not spawn a burst.
    assert loop.tick() == 0
    assert len(jobs_repo.list()) == 1

    # After the next slot passes, exactly one more job is created.
    assert loop.tick(T0 + timedelta(seconds=1201)) == 1
    assert len(jobs_repo.list()) == 2


def test_cron_missed_slots_are_coalesced(database: Database, schedules_repo: SchedulesRepo) -> None:
    clock = FakeClock(T0 + timedelta(minutes=16))
    spec = ScheduleSpec(
        id="test.cron",
        job_type="test.job",
        kind="cron",
        cron="*/5 * * * *",
        timezone="UTC",
    )
    _insert(schedules_repo, spec, next_run_at=T0)
    loop = SchedulerLoop(db=database, clock=clock, registry=_registry(), tick_seconds=15)

    assert loop.tick() == 1
    jobs = JobsRepo(database).list()
    assert len(jobs) == 1
    assert jobs[0].idempotency_key == f"sched:test.cron:{format_utc(T0)}"
    schedule = schedules_repo.get("test.cron")
    assert schedule is not None
    assert schedule.last_enqueued_slot == T0
    assert schedule.next_run_at == T0 + timedelta(minutes=20)


def test_skip_policy_respects_grace(database: Database, schedules_repo: SchedulesRepo) -> None:
    _insert(
        schedules_repo,
        _interval_spec(schedule_id="a.within", misfire="skip", grace=60),
        next_run_at=T0,
    )
    _insert(
        schedules_repo,
        _interval_spec(schedule_id="b.late", misfire="skip", grace=60),
        next_run_at=T0,
    )
    clock = FakeClock(T0 + timedelta(seconds=30))
    loop = SchedulerLoop(db=database, clock=clock, registry=_registry(), tick_seconds=15)

    # a.within is 30s late <= grace 60 -> enqueue. b.late is also only 30s late at this tick.
    # Move b.late's next_run_at into the past beyond grace before ticking.
    with database.write() as conn:
        conn.execute(
            "UPDATE schedules SET next_run_at = ? WHERE id = ?",
            (format_utc(T0 - timedelta(seconds=100)), "b.late"),
        )

    assert loop.tick() == 1
    jobs = JobsRepo(database).list()
    assert len(jobs) == 1
    assert jobs[0].idempotency_key == f"sched:a.within:{format_utc(T0)}"

    within = schedules_repo.get("a.within")
    assert within is not None
    assert within.last_enqueued_slot == T0
    assert within.next_run_at == T0 + timedelta(seconds=300)

    late = schedules_repo.get("b.late")
    assert late is not None
    assert late.last_enqueued_slot is None
    assert late.last_run_at == T0 + timedelta(seconds=30)
    # First cadence slot strictly after now: slot (T0-100s) + 300s.
    assert late.next_run_at == T0 + timedelta(seconds=200)


def test_existing_job_idempotency_key_does_not_block_schedule_advance(
    database: Database, schedules_repo: SchedulesRepo
) -> None:
    clock = FakeClock(T0)
    _insert(schedules_repo, _interval_spec(), next_run_at=T0)
    jobs_repo = JobsRepo(database)
    existing = jobs_repo.enqueue(
        type="test.job",
        run_after=T0,
        idempotency_key=f"sched:test.interval:{format_utc(T0)}",
        now=T0,
    )
    assert existing is not None
    loop = SchedulerLoop(db=database, clock=clock, registry=_registry(), tick_seconds=15)

    assert loop.tick() == 0
    assert len(jobs_repo.list()) == 1
    schedule = schedules_repo.get("test.interval")
    assert schedule is not None
    assert schedule.last_enqueued_slot == T0
    assert schedule.next_run_at == T0 + timedelta(seconds=300)


def test_unregistered_handler_type_is_skipped_but_schedule_advances(
    database: Database, schedules_repo: SchedulesRepo
) -> None:
    spec = ScheduleSpec(
        id="test.unknown",
        job_type="unknown.job",
        kind="interval",
        interval_seconds=300,
        timezone="UTC",
    )
    _insert(schedules_repo, spec, next_run_at=T0)
    clock = FakeClock(T0)
    loop = SchedulerLoop(db=database, clock=clock, registry=_registry(), tick_seconds=15)

    assert loop.tick() == 0
    assert JobsRepo(database).list() == []
    schedule = schedules_repo.get("test.unknown")
    assert schedule is not None
    assert schedule.last_run_at == T0
    assert schedule.last_enqueued_slot is None
    assert schedule.next_run_at == T0 + timedelta(seconds=300)


def test_heartbeat_written_without_due_schedules(database: Database, kv_repo: KvRepo) -> None:
    clock = FakeClock(T0)
    loop = SchedulerLoop(db=database, clock=clock, registry=_registry(), tick_seconds=15)
    assert loop.tick() == 0
    assert kv_repo.get_json(HEARTBEAT_KEY) == format_utc(T0)


async def test_scheduler_run_ticks_and_exits_on_stop(database: Database, kv_repo: KvRepo) -> None:
    clock = FakeClock(T0)
    loop = SchedulerLoop(db=database, clock=clock, registry=_registry(), tick_seconds=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(loop.run(stop))
    await asyncio.sleep(0.03)
    stop.set()
    await asyncio.wait_for(task, timeout=1.0)
    assert kv_repo.get_json(HEARTBEAT_KEY) == format_utc(T0)
