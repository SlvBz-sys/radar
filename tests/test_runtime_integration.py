from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from radar.core.config import Settings
from radar.core.constants import HEARTBEAT_KEY
from radar.core.contracts import ScheduleSpec
from radar.core.db import Database, open_connection
from radar.core.doctor import has_failures, run_health
from radar.core.errors import ConfigError
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.runtime import build_registry, serve_async
from radar.core.timeutil import format_utc, now_utc
from tests.helpers import wait_until


def test_build_registry_contains_builtin_noop() -> None:
    registry = build_registry()
    spec = registry.get("core.noop")
    assert spec is not None
    assert spec.concurrency_group == "default"
    assert registry.types_by_group() == {"default": ("core.noop",)}


async def test_serve_async_runs_scheduled_job_and_stops_gracefully(
    settings: Settings, database: Database
) -> None:
    fast = settings.model_copy(update={"scheduler_tick_seconds": 0.05})
    now = now_utc()
    spec = ScheduleSpec(
        id="core.noop.every",
        job_type="core.noop",
        kind="interval",
        interval_seconds=60,
        timezone="UTC",
        payload={},
    )
    SchedulesRepo(database).insert(spec=spec, owner="core", next_run_at=now, now=now)

    stop = asyncio.Event()
    task = asyncio.create_task(serve_async(fast, stop_event=stop))
    try:
        await wait_until(
            lambda: any(
                job.type == "core.noop" and job.status == "done"
                for job in JobsRepo(database).list()
            ),
            timeout=4.0,
        )
        done_jobs = [
            job
            for job in JobsRepo(database).list()
            if job.type == "core.noop" and job.status == "done"
        ]
        assert len(done_jobs) == 1
        assert done_jobs[0].progress is not None
        assert done_jobs[0].progress["percent"] == 100

        kv = KvRepo(database)
        heartbeat = kv.get_json(HEARTBEAT_KEY)
        assert isinstance(heartbeat, str)
        assert heartbeat.endswith("Z")

        checks = run_health(fast, database)
        assert not has_failures(checks)
        names = {check.name: check.status for check in checks}
        assert names["heartbeat"] == "ok"
        assert names["schema"] == "ok"
        assert names["vault"] == "ok"
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=4.0)

    assert not [job for job in JobsRepo(database).list() if job.status == "running"]


async def test_serve_async_requires_initialized_database(settings: Settings) -> None:
    stop = asyncio.Event()
    with pytest.raises(ConfigError, match="database"):
        await serve_async(settings, stop_event=stop)
    assert not (settings.resolved_db_path).exists()


async def test_serve_async_rejects_pending_migrations(settings: Settings) -> None:
    settings.ensure_data_dirs()
    conn = open_connection(settings.resolved_db_path)
    conn.close()
    with pytest.raises(ConfigError, match="pending migration"):
        await serve_async(settings, stop_event=asyncio.Event())


async def test_runtime_health_accepts_fresh_heartbeat(
    settings: Settings, database: Database
) -> None:
    now = now_utc()
    KvRepo(database).set_json(HEARTBEAT_KEY, format_utc(now), now=now)
    checks = run_health(settings, database, now=now)
    assert not has_failures(checks)


async def test_runtime_health_rejects_stale_heartbeat(
    settings: Settings, database: Database
) -> None:
    now = now_utc()
    KvRepo(database).set_json(HEARTBEAT_KEY, format_utc(now), now=now)
    later = now + timedelta(seconds=60)
    checks = run_health(settings, database, now=later)
    statuses = {check.name: check.status for check in checks}
    assert statuses["heartbeat"] == "error"
