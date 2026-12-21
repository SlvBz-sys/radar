from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from radar.core.collect.sync import sync_sources
from radar.core.config import Settings
from radar.core.constants import HEARTBEAT_KEY
from radar.core.contracts import ScheduleSpec
from radar.core.db import Database, open_connection
from radar.core.doctor import has_failures, run_health
from radar.core.errors import ConfigError
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.repositories.sources import SourcesRepo
from radar.core.runtime import build_registry, serve_async
from radar.core.timeutil import format_utc, now_utc
from tests.helpers import wait_until


def test_build_registry_contains_builtin_noop() -> None:
    registry = build_registry()
    spec = registry.get("core.noop")
    assert spec is not None
    assert spec.concurrency_group == "default"
    groups = registry.types_by_group()
    assert groups["default"] == ("core.noop",)
    assert groups["fetch"] == ("core.fetch_source",)


async def test_serve_async_seeds_core_schedules_idempotently(
    settings: Settings, database: Database
) -> None:
    fast = settings.model_copy(update={"scheduler_tick_seconds": 0.05})
    stop1 = asyncio.Event()
    task1 = asyncio.create_task(serve_async(fast, stop_event=stop1))
    try:
        await wait_until(
            lambda: KvRepo(database).get_json(HEARTBEAT_KEY) is not None,
            timeout=3.0,
        )
    finally:
        stop1.set()
        await asyncio.wait_for(task1, timeout=3.0)

    schedules = {row.id: row for row in SchedulesRepo(database).list()}
    expected = {
        "core.backup",
        "core.integrity",
        "core.status_note",
        "core.sync_sources",
        "core.prune_jobs",
    }
    assert expected <= set(schedules)
    assert all(schedules[schedule_id].owner == "core" for schedule_id in expected)
    next_runs = {schedule_id: schedules[schedule_id].next_run_at for schedule_id in expected}

    stop2 = asyncio.Event()
    task2 = asyncio.create_task(serve_async(fast, stop_event=stop2))
    try:
        await asyncio.sleep(0.1)
    finally:
        stop2.set()
        await asyncio.wait_for(task2, timeout=3.0)

    schedules2 = {row.id: row for row in SchedulesRepo(database).list()}
    for schedule_id in expected:
        assert schedules2[schedule_id].next_run_at == next_runs[schedule_id]
        assert schedules2[schedule_id].enabled is True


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


async def test_serve_async_fetches_scheduled_rss_source(
    settings: Settings,
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources_file = tmp_path / "sources.yaml"
    sources_file.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "sources": [
                    {
                        "id": "hn",
                        "title": "HN",
                        "adapter": "rss",
                        "endpoint": "https://example.com/feed",
                        "poll_interval": "5m",
                        "enabled": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    fast = settings.model_copy(
        update={
            "scheduler_tick_seconds": 0.05,
            "sources_file": sources_file,
        }
    )
    past = now_utc() - timedelta(hours=1)
    assert sync_sources(fast, database, now=past).created == 1

    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
    <link>https://example.com</link><description>d</description>
    <item><title>Runtime post</title><link>https://example.com/p1</link>
    <guid isPermaLink="false">runtime-1</guid><description>sum</description>
    <pubDate>Sun, 20 Dec 2026 07:00:00 GMT</pubDate></item></channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            content=rss,
            headers={"ETag": '"runtime-etag"'},
        )

    from radar.core import runtime as runtime_module
    from radar.core.collect.http import AsyncHttpClient

    def make_client(config: Settings) -> AsyncHttpClient:
        return AsyncHttpClient(config, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(runtime_module, "AsyncHttpClient", make_client)

    stop = asyncio.Event()
    task = asyncio.create_task(serve_async(fast, stop_event=stop))
    try:
        await wait_until(
            lambda: RawItemsRepo(database).known_external_ids("hn") == frozenset({"runtime-1"}),
            timeout=5.0,
        )
        await wait_until(
            lambda: any(
                job.type == "core.fetch_source" and job.status == "done"
                for job in JobsRepo(database).list()
            ),
            timeout=5.0,
        )
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=4.0)

    source = SourcesRepo(database).get("hn")
    assert source is not None
    assert source.etag == '"runtime-etag"'
    assert source.status == "ok"
    assert source.last_success_at is not None
    with database.read() as conn:
        row = conn.execute("SELECT title, revision FROM raw_items").fetchone()
    assert row is not None
    assert row["title"] == "Runtime post"
    assert row["revision"] == 1
