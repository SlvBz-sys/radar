from __future__ import annotations

import asyncio
import io
import json
import time
from datetime import UTC, datetime

import pytest
from pydantic import BaseModel, ConfigDict

from radar.core.clock import Clock, SystemClock
from radar.core.config import Settings
from radar.core.contracts import HandlerSpec, JobContext
from radar.core.db import Database
from radar.core.errors import (
    ConfigError,
    PermanentJobError,
    RetryableJobError,
    RetryLaterJobError,
)
from radar.core.jobs.registry import HandlerRegistry
from radar.core.jobs.worker import WorkerPool
from radar.core.logging import configure_logging
from radar.core.repositories.jobs import JobRow, JobsRepo
from tests.helpers import FakeClock, RecordingVault, StubHttpClient, wait_until

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)


class EmptyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _registry(*specs: HandlerSpec) -> HandlerRegistry:
    registry = HandlerRegistry()
    for spec in specs:
        registry.register(spec)
    return registry


def _pool(
    settings: Settings,
    database: Database,
    clock: Clock,
    registry: HandlerRegistry,
    *,
    poll_interval_seconds: float = 0.005,
    shutdown_grace_seconds: float = 0.5,
    vault: RecordingVault | None = None,
) -> WorkerPool:
    return WorkerPool(
        config=settings,
        db=database,
        clock=clock,
        registry=registry,
        http=StubHttpClient(),
        vault=vault if vault is not None else RecordingVault(),
        poll_interval_seconds=poll_interval_seconds,
        shutdown_grace_seconds=shutdown_grace_seconds,
    )


async def _stop(pool: WorkerPool, task: asyncio.Task[None]) -> None:
    pool.request_stop()
    await asyncio.wait_for(task, timeout=3.0)


def _job(repo: JobsRepo, job_id: int) -> JobRow:
    job = repo.get(job_id)
    assert job is not None
    return job


async def test_slow_fetch_group_does_not_block_cpu_group(
    settings: Settings, database: Database
) -> None:
    clock = FakeClock(T0)
    slow_started = asyncio.Event()
    slow_finished = asyncio.Event()
    fast_ran = asyncio.Event()

    async def slow(ctx: JobContext, payload: EmptyPayload) -> None:
        del ctx, payload
        slow_started.set()
        await asyncio.sleep(0.2)
        slow_finished.set()

    async def fast(ctx: JobContext, payload: EmptyPayload) -> None:
        del ctx, payload
        fast_ran.set()

    registry = _registry(
        HandlerSpec(
            type="test.slow_fetch",
            payload_model=EmptyPayload,
            run=slow,
            concurrency_group="fetch",
        ),
        HandlerSpec(
            type="test.fast_cpu",
            payload_model=EmptyPayload,
            run=fast,
            concurrency_group="cpu",
        ),
    )
    repo = JobsRepo(database)
    now = clock.now()
    fetch_id = repo.enqueue(type="test.slow_fetch", run_after=now, now=now)
    cpu_id = repo.enqueue(type="test.fast_cpu", run_after=now, now=now)
    assert fetch_id is not None and cpu_id is not None

    pool = _pool(settings, database, clock, registry)
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: fast_ran.is_set() and slow_started.is_set())
        assert not slow_finished.is_set()
        await wait_until(lambda: slow_finished.is_set())
        await wait_until(lambda: _job(repo, fetch_id).status == "done")
    finally:
        await _stop(pool, task)

    assert _job(repo, cpu_id).status == "done"
    assert _job(repo, fetch_id).status == "done"


async def test_group_concurrency_limit_is_respected(settings: Settings, database: Database) -> None:
    clock = FakeClock(T0)
    active = 0
    max_active = 0
    completed: list[int] = []

    async def work(ctx: JobContext, payload: EmptyPayload) -> None:
        nonlocal active, max_active
        del payload
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.04)
        active -= 1
        completed.append(ctx.job_id)

    registry = _registry(
        HandlerSpec(
            type="test.cpu",
            payload_model=EmptyPayload,
            run=work,
            concurrency_group="cpu",
        )
    )
    repo = JobsRepo(database)
    now = clock.now()
    ids = [repo.enqueue(type="test.cpu", run_after=now, now=now) for _ in range(3)]
    assert all(job_id is not None for job_id in ids)

    pool = _pool(settings, database, clock, registry)
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: len(completed) == 3, timeout=3.0)
    finally:
        await _stop(pool, task)

    # Default cpu concurrency is 1.
    assert max_active == 1
    assert all(_job(repo, job_id).status == "done" for job_id in ids if job_id is not None)


async def test_retryable_error_backoff_then_success(settings: Settings, database: Database) -> None:
    clock = SystemClock("UTC")
    calls = 0
    done = asyncio.Event()

    async def flaky(ctx: JobContext, payload: EmptyPayload) -> None:
        nonlocal calls
        del ctx, payload
        calls += 1
        if calls < 3:
            raise RetryableJobError(f"fail {calls}")
        done.set()

    spec = HandlerSpec(
        type="test.flaky",
        payload_model=EmptyPayload,
        run=flaky,
        timeout_seconds=5,
        max_attempts=3,
        backoff_base_seconds=0.01,
        backoff_max_seconds=0.03,
    )
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(
        type="test.flaky",
        run_after=now,
        max_attempts=3,
        now=now,
    )
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: _job(repo, job_id).status == "done", timeout=3.0)
    finally:
        await _stop(pool, task)

    job = _job(repo, job_id)
    assert calls == 3
    assert job.attempts == 3
    assert job.last_error is None


async def test_retry_later_honours_delay(settings: Settings, database: Database) -> None:
    clock = SystemClock("UTC")
    calls = 0
    timestamps: list[float] = []
    done = asyncio.Event()

    async def rate_limited(ctx: JobContext, payload: EmptyPayload) -> None:
        nonlocal calls
        del ctx, payload
        calls += 1
        timestamps.append(time.monotonic())
        if calls == 1:
            raise RetryLaterJobError(0.05, "rate limit")
        done.set()

    spec = HandlerSpec(
        type="test.later",
        payload_model=EmptyPayload,
        run=rate_limited,
        timeout_seconds=5,
        max_attempts=2,
    )
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.later", run_after=now, max_attempts=2, now=now)
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: done.is_set(), timeout=3.0)
        await wait_until(lambda: _job(repo, job_id).status == "done")
    finally:
        await _stop(pool, task)

    assert calls == 2
    assert timestamps[1] - timestamps[0] >= 0.04
    assert _job(repo, job_id).attempts == 2


async def test_permanent_error_goes_dead_without_retry(
    settings: Settings, database: Database
) -> None:
    clock = FakeClock(T0)
    calls = 0

    async def permanent(ctx: JobContext, payload: EmptyPayload) -> None:
        nonlocal calls
        del ctx, payload
        calls += 1
        raise PermanentJobError("nope")

    spec = HandlerSpec(
        type="test.permanent",
        payload_model=EmptyPayload,
        run=permanent,
        max_attempts=3,
    )
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.permanent", run_after=now, max_attempts=3, now=now)
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: _job(repo, job_id).status == "dead", timeout=3.0)
        await asyncio.sleep(0.03)
    finally:
        await _stop(pool, task)

    job = _job(repo, job_id)
    assert calls == 1
    assert job.attempts == 1
    assert job.last_error == "nope"


async def test_invalid_payload_is_dead_before_handler(
    settings: Settings, database: Database
) -> None:
    clock = FakeClock(T0)
    called = False

    async def should_not_run(ctx: JobContext, payload: EmptyPayload) -> None:
        nonlocal called
        del ctx, payload
        called = True

    spec = HandlerSpec(type="test.strict", payload_model=EmptyPayload, run=should_not_run)
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(
        type="test.strict",
        payload={"unexpected": True},
        run_after=now,
        max_attempts=3,
        now=now,
    )
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: _job(repo, job_id).status == "dead", timeout=3.0)
    finally:
        await _stop(pool, task)

    job = _job(repo, job_id)
    assert not called
    assert job.attempts == 1
    assert job.last_error is not None
    assert job.last_error.startswith("invalid payload:")


async def test_timeout_marks_dead_when_attempts_exhausted(
    settings: Settings, database: Database
) -> None:
    clock = FakeClock(T0)

    async def hang(ctx: JobContext, payload: EmptyPayload) -> None:
        del ctx, payload
        await asyncio.sleep(10)

    spec = HandlerSpec(
        type="test.timeout",
        payload_model=EmptyPayload,
        run=hang,
        timeout_seconds=1,
        max_attempts=1,
    )
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.timeout", run_after=now, max_attempts=1, now=now)
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: _job(repo, job_id).status == "dead", timeout=4.0)
    finally:
        await _stop(pool, task)

    job = _job(repo, job_id)
    assert job.attempts == 1
    assert job.last_error is not None
    assert "timeout after 1s" in job.last_error


async def test_running_job_can_be_cancelled_by_user(settings: Settings, database: Database) -> None:
    clock = FakeClock(T0)
    started = asyncio.Event()

    async def cancellable(ctx: JobContext, payload: EmptyPayload) -> None:
        del payload
        started.set()
        while True:
            await asyncio.sleep(0.005)
            ctx.check_cancelled()

    spec = HandlerSpec(
        type="test.cancellable",
        payload_model=EmptyPayload,
        run=cancellable,
        timeout_seconds=30,
        max_attempts=3,
    )
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.cancellable", run_after=now, max_attempts=3, now=now)
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: started.is_set(), timeout=2.0)
        cancelled = repo.cancel(job_id, reason="stop it", now=clock.now())
        assert cancelled is not None and cancelled.status == "running"
        await wait_until(lambda: _job(repo, job_id).status == "cancelled", timeout=2.0)
    finally:
        await _stop(pool, task)

    job = _job(repo, job_id)
    assert job.cancel_reason == "stop it"
    assert job.attempts == 1
    assert job.finished_at is not None


async def test_graceful_shutdown_requeues_running_job(
    settings: Settings, database: Database
) -> None:
    clock = FakeClock(T0)
    started = asyncio.Event()

    async def cooperative(ctx: JobContext, payload: EmptyPayload) -> None:
        del payload
        started.set()
        while True:
            await asyncio.sleep(0.005)
            ctx.check_cancelled()

    spec = HandlerSpec(
        type="test.coop",
        payload_model=EmptyPayload,
        run=cooperative,
        timeout_seconds=30,
        max_attempts=1,
    )
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.coop", run_after=now, max_attempts=1, now=now)
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: started.is_set(), timeout=2.0)
    finally:
        pool.request_stop()
        await asyncio.wait_for(task, timeout=2.0)

    job = _job(repo, job_id)
    assert job.status == "queued"
    assert job.attempts == 0
    assert job.cancel_requested_at is None
    assert job.cancel_reason is None
    assert job.run_after == T0


async def test_forced_shutdown_cancels_task_and_requeues(
    settings: Settings, database: Database
) -> None:
    clock = FakeClock(T0)
    started = asyncio.Event()

    async def stubborn(ctx: JobContext, payload: EmptyPayload) -> None:
        del ctx, payload
        started.set()
        await asyncio.sleep(60)

    spec = HandlerSpec(
        type="test.stubborn",
        payload_model=EmptyPayload,
        run=stubborn,
        timeout_seconds=300,
        max_attempts=1,
    )
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.stubborn", run_after=now, max_attempts=1, now=now)
    assert job_id is not None

    pool = _pool(
        settings,
        database,
        clock,
        _registry(spec),
        shutdown_grace_seconds=0.05,
    )
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: started.is_set(), timeout=2.0)
    finally:
        pool.request_stop()
        await asyncio.wait_for(task, timeout=2.0)

    job = _job(repo, job_id)
    assert job.status == "queued"
    assert job.attempts == 0
    assert job.locked_by is None


async def test_progress_is_visible_while_job_runs(settings: Settings, database: Database) -> None:
    clock = FakeClock(T0)
    progress_set = asyncio.Event()
    release = asyncio.Event()

    async def reporting(ctx: JobContext, payload: EmptyPayload) -> None:
        del payload
        ctx.set_progress(percent=40, message="step one")
        progress_set.set()
        await release.wait()
        ctx.set_progress(percent=100, message="done")

    spec = HandlerSpec(type="test.progress", payload_model=EmptyPayload, run=reporting)
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.progress", run_after=now, max_attempts=3, now=now)
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: progress_set.is_set(), timeout=2.0)
        await wait_until(
            lambda: (_job(repo, job_id).progress or {}).get("percent") == 40,
            timeout=2.0,
        )
        waiting = _job(repo, job_id)
        assert waiting.status == "running"
        assert waiting.progress is not None
        assert waiting.progress["message"] == "step one"
        release.set()
        await wait_until(lambda: _job(repo, job_id).status == "done", timeout=2.0)
    finally:
        release.set()
        await _stop(pool, task)

    final = _job(repo, job_id)
    assert final.progress is not None
    assert final.progress["percent"] == 100


async def test_worker_recovers_own_running_jobs_on_start(
    settings: Settings, database: Database
) -> None:
    clock = FakeClock(T0)
    done = asyncio.Event()

    async def ok(ctx: JobContext, payload: EmptyPayload) -> None:
        del ctx, payload
        done.set()

    spec = HandlerSpec(type="test.ok", payload_model=EmptyPayload, run=ok)
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.ok", run_after=now, max_attempts=3, now=now)
    assert job_id is not None
    claimed = repo.claim_next(
        types=["test.ok"],
        timeouts={"test.ok": 30},
        worker_id=settings.worker_id,
        now=now,
    )
    assert claimed is not None and claimed.id == job_id
    assert _job(repo, job_id).status == "running"

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: _job(repo, job_id).status == "done", timeout=2.0)
    finally:
        await _stop(pool, task)

    job = _job(repo, job_id)
    assert done.is_set()
    assert job.attempts == 2
    assert job.locked_by is None


async def test_expired_foreign_lease_is_reaped_and_reclaimed(
    settings: Settings, database: Database
) -> None:
    clock = FakeClock(T0)
    done = asyncio.Event()

    async def ok(ctx: JobContext, payload: EmptyPayload) -> None:
        del ctx, payload
        done.set()

    spec = HandlerSpec(type="test.ok", payload_model=EmptyPayload, run=ok)
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.ok", run_after=now, max_attempts=3, now=now)
    assert job_id is not None
    claimed = repo.claim_next(
        types=["test.ok"],
        timeouts={"test.ok": 30},
        worker_id="other-worker",
        now=now,
    )
    assert claimed is not None
    clock.advance(31)

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: _job(repo, job_id).status == "done", timeout=2.0)
    finally:
        await _stop(pool, task)

    job = _job(repo, job_id)
    assert done.is_set()
    assert job.attempts == 2


async def test_worker_binds_job_id_in_handler_logs(settings: Settings, database: Database) -> None:
    clock = FakeClock(T0)
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)

    async def logging_handler(ctx: JobContext, payload: EmptyPayload) -> None:
        del payload
        ctx.log.info("hello from handler", extra={"event": "handler_event"})

    spec = HandlerSpec(
        type="test.logging",
        payload_model=EmptyPayload,
        run=logging_handler,
    )
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.logging", run_after=now, max_attempts=3, now=now)
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec))
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: _job(repo, job_id).status == "done", timeout=2.0)
    finally:
        await _stop(pool, task)

    events = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
    handler_events = [event for event in events if event.get("event") == "handler_event"]
    assert len(handler_events) == 1
    assert handler_events[0]["job_id"] == job_id
    assert handler_events[0]["component"] == "jobs.handler"


async def test_worker_passes_vault_to_handler(settings: Settings, database: Database) -> None:
    clock = FakeClock(T0)
    recording = RecordingVault()

    async def uses_vault(ctx: JobContext, payload: EmptyPayload) -> None:
        del payload
        ctx.vault.create_note(
            owner="test",
            path="note.md",
            template="test:t.j2",
            context={"a": 1},
            frontmatter={"type": "test"},
        )

    spec = HandlerSpec(type="test.vault", payload_model=EmptyPayload, run=uses_vault)
    repo = JobsRepo(database)
    now = clock.now()
    job_id = repo.enqueue(type="test.vault", run_after=now, max_attempts=3, now=now)
    assert job_id is not None

    pool = _pool(settings, database, clock, _registry(spec), vault=recording)
    task = asyncio.create_task(pool.run())
    try:
        await wait_until(lambda: _job(repo, job_id).status == "done", timeout=2.0)
    finally:
        await _stop(pool, task)

    assert recording.calls == [("create_note", "test", "note.md", "test:t.j2", {"a": 1})]


def test_unknown_concurrency_group_fails_fast(settings: Settings, database: Database) -> None:
    async def noop(ctx: JobContext, payload: EmptyPayload) -> None:
        del ctx, payload

    spec = HandlerSpec(
        type="test.weird",
        payload_model=EmptyPayload,
        run=noop,
        concurrency_group="weird",
    )
    with pytest.raises(ConfigError, match="unknown concurrency group"):
        _pool(settings, database, FakeClock(T0), _registry(spec))
