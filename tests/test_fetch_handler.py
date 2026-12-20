from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from radar.core.collect.dryrun import dry_run_source
from radar.core.collect.fetch import fetch_source, source_poll_schedule_id
from radar.core.collect.http import AsyncHttpClient
from radar.core.collect.registry import build_default_adapters
from radar.core.collect.sync import sync_sources
from radar.core.config import Settings
from radar.core.db import Database
from radar.core.errors import (
    ConfigError,
    PermanentJobError,
    RetryableJobError,
    RetryLaterJobError,
)
from radar.core.logging import get_logger
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.repositories.sources import SourcesRepo
from radar.core.timeutil import format_utc
from tests.helpers import FakeClock

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)


def _feed(guid: str = "g1", title: str = "Original title") -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Feed</title><link>https://example.com</link>
<description>d</description>
<item><title>{title}</title><link>https://example.com/post-1</link>
<guid isPermaLink="false">{guid}</guid><description>Summary</description>
<pubDate>Sun, 20 Dec 2026 07:00:00 GMT</pubDate></item>
</channel></rss>""".encode()


class DummyContext:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        clock: FakeClock,
        http: AsyncHttpClient,
    ) -> None:
        self.job_id = 1
        self.config = settings
        self.clock = clock
        self.db = db
        self.http = http
        self.log = get_logger("test.fetch")
        self.progress: list[tuple[int | None, str | None]] = []

    def set_progress(self, percent: int | None = None, message: str | None = None) -> None:
        self.progress.append((percent, message))

    def check_cancelled(self) -> None:
        return None


def _cfg(
    settings: Settings,
    tmp_path: Path,
    sources: list[dict[str, Any]],
) -> Settings:
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "sources": sources}), encoding="utf-8")
    return settings.model_copy(update={"sources_file": path})


def _rss(id_: str = "hn", **overrides: Any) -> dict[str, Any]:
    source: dict[str, Any] = {
        "id": id_,
        "title": "Example feed",
        "adapter": "rss",
        "endpoint": "https://example.com/feed",
        "poll_interval": "30m",
        "enabled": True,
    }
    source.update(overrides)
    return source


async def test_fetch_source_success_304_and_update(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1

    clock = FakeClock(T0)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        call = len(requests)
        if call == 1:
            return httpx.Response(
                200,
                content=_feed("g1", "Original title"),
                headers={"ETag": "e1", "Last-Modified": "lm1"},
            )
        if call == 2:
            return httpx.Response(304)
        return httpx.Response(
            200,
            content=_feed("g1", "Updated title"),
            headers={"ETag": "e2", "Last-Modified": "lm2"},
        )

    http = AsyncHttpClient(settings, transport=httpx.MockTransport(handler))
    ctx = DummyContext(settings, database, clock, http)
    adapters = build_default_adapters()
    sources_repo = SourcesRepo(database)
    raw_repo = RawItemsRepo(database)

    try:
        # First fetch: 200, inserts raw item and stores state.
        await fetch_source(ctx, "hn", adapters)  # type: ignore[arg-type]
        assert "if-none-match" not in requests[0].headers
        assert raw_repo.known_external_ids("hn") == frozenset({"g1"})
        with database.read() as conn:
            row = conn.execute("SELECT * FROM raw_items").fetchone()
        assert row is not None
        assert row["title"] == "Original title"
        assert row["revision"] == 1
        source = sources_repo.get("hn")
        assert source is not None
        assert source.etag == "e1"
        assert source.last_modified == "lm1"
        assert source.status == "ok"
        assert source.consecutive_failures == 0
        assert source.last_error is None
        assert source.last_success_at == T0
        assert source.last_attempt_at == T0
        assert ctx.progress == [(10, "fetching hn"), (100, "fetched hn")]
        schedule = SchedulesRepo(database).get(source_poll_schedule_id("hn"))
        assert schedule is not None and schedule.enabled is True

        # Second fetch: conditional GET -> 304, no raw changes, state timestamp updated.
        t1 = T0 + timedelta(minutes=30)
        clock.set(t1)
        ctx.progress.clear()
        await fetch_source(ctx, "hn", adapters)  # type: ignore[arg-type]
        assert requests[1].headers["if-none-match"] == "e1"
        assert requests[1].headers["if-modified-since"] == "lm1"
        with database.read() as conn:
            row = conn.execute("SELECT * FROM raw_items").fetchone()
        assert row is not None
        assert row["revision"] == 1
        assert row["last_seen_at"] == format_utc(T0)
        source = sources_repo.get("hn")
        assert source is not None
        assert source.etag == "e1"
        assert source.last_success_at == t1
        assert source.consecutive_failures == 0
        assert ctx.progress == [(10, "fetching hn"), (100, "fetched hn")]

        # Third fetch: source changed the record -> revision bump in place.
        t2 = T0 + timedelta(hours=1)
        clock.set(t2)
        await fetch_source(ctx, "hn", adapters)  # type: ignore[arg-type]
        with database.read() as conn:
            row = conn.execute("SELECT * FROM raw_items").fetchone()
        assert row is not None
        assert row["title"] == "Updated title"
        assert row["revision"] == 2
        assert row["content_changed_at"] == format_utc(t2)
        source = sources_repo.get("hn")
        assert source is not None
        assert source.etag == "e2"
        assert source.last_modified == "lm2"
        assert source.last_success_at == t2
    finally:
        await http.aclose()


async def test_retryable_failures_degrade_after_three_then_reset_on_success(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1
    clock = FakeClock(T0)
    state = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        if state["fail"]:
            return httpx.Response(500)
        return httpx.Response(200, content=_feed())

    http = AsyncHttpClient(
        settings,
        transport=httpx.MockTransport(handler),
        retry_attempts=1,
    )
    ctx = DummyContext(settings, database, clock, http)
    adapters = build_default_adapters()
    sources_repo = SourcesRepo(database)

    try:
        for attempt in range(1, 4):
            clock.set(T0 + timedelta(minutes=attempt))
            with pytest.raises(RetryableJobError, match="HTTP 500"):
                await fetch_source(ctx, "hn", adapters)  # type: ignore[arg-type]
            source = sources_repo.get("hn")
            assert source is not None
            assert source.consecutive_failures == attempt
            expected_status = "degraded" if attempt >= 3 else "ok"
            assert source.status == expected_status
            assert source.last_error is not None and "HTTP 500" in source.last_error
            assert source.etag is None
            schedule = SchedulesRepo(database).get(source_poll_schedule_id("hn"))
            assert schedule is not None and schedule.enabled is True

        state["fail"] = False
        clock.set(T0 + timedelta(minutes=10))
        await fetch_source(ctx, "hn", adapters)  # type: ignore[arg-type]
        source = sources_repo.get("hn")
        assert source is not None
        assert source.status == "ok"
        assert source.consecutive_failures == 0
        assert source.last_error is None
        assert source.etag is None  # feed has no ETag header
        assert RawItemsRepo(database).known_external_ids("hn") == frozenset({"g1"})
    finally:
        await http.aclose()


async def test_retry_later_degrades_source_without_disabling_schedule(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(429, headers={"Retry-After": "120"})

    clock = FakeClock(T0)
    http = AsyncHttpClient(
        settings,
        transport=httpx.MockTransport(handler),
        retry_attempts=1,
    )
    ctx = DummyContext(settings, database, clock, http)
    try:
        with pytest.raises(RetryLaterJobError) as exc_info:
            await fetch_source(ctx, "hn", build_default_adapters())  # type: ignore[arg-type]
        assert exc_info.value.delay_seconds == 120.0
        source = SourcesRepo(database).get("hn")
        assert source is not None
        assert source.status == "degraded"
        assert source.consecutive_failures == 1
        assert source.last_error is not None and "HTTP 429" in source.last_error
        schedule = SchedulesRepo(database).get(source_poll_schedule_id("hn"))
        assert schedule is not None and schedule.enabled is True
    finally:
        await http.aclose()


async def test_permanent_404_marks_dead_disables_schedule_and_skips_later(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        return httpx.Response(404)

    clock = FakeClock(T0)
    http = AsyncHttpClient(
        settings,
        transport=httpx.MockTransport(handler),
        retry_attempts=1,
    )
    ctx = DummyContext(settings, database, clock, http)
    adapters = build_default_adapters()
    try:
        with pytest.raises(PermanentJobError, match="HTTP 404"):
            await fetch_source(ctx, "hn", adapters)  # type: ignore[arg-type]
        source = SourcesRepo(database).get("hn")
        assert source is not None
        assert source.status == "dead"
        assert source.consecutive_failures == 1
        assert source.last_error is not None and "HTTP 404" in source.last_error
        schedule = SchedulesRepo(database).get(source_poll_schedule_id("hn"))
        assert schedule is not None and schedule.enabled is False

        # A manual/queued fetch for a dead source is a no-op and never hits the network.
        clock.set(T0 + timedelta(hours=1))
        ctx.progress.clear()
        await fetch_source(ctx, "hn", adapters)  # type: ignore[arg-type]
        assert calls == 1
        assert ctx.progress == []
        assert RawItemsRepo(database).known_external_ids("hn") == frozenset()
    finally:
        await http.aclose()


async def test_disabled_source_is_noop(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss(enabled=False)])
    assert sync_sources(cfg, database, now=T0).created == 1

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"HTTP must not be called for disabled source: {request.url}")

    clock = FakeClock(T0)
    http = AsyncHttpClient(settings, transport=httpx.MockTransport(handler))
    ctx = DummyContext(settings, database, clock, http)
    try:
        await fetch_source(ctx, "hn", build_default_adapters())  # type: ignore[arg-type]
        assert ctx.progress == []
        source = SourcesRepo(database).get("hn")
        assert source is not None and source.status == "disabled"
        assert RawItemsRepo(database).known_external_ids("hn") == frozenset()
    finally:
        await http.aclose()


async def test_unknown_source_noop_and_unknown_adapter_dead(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1
    clock = FakeClock(T0)
    http = AsyncHttpClient(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    ctx = DummyContext(settings, database, clock, http)
    adapters = build_default_adapters()
    try:
        await fetch_source(ctx, "missing", adapters)  # type: ignore[arg-type]
        assert ctx.progress == []

        with database.write() as conn:
            conn.execute("UPDATE sources SET adapter = 'mystery' WHERE id = 'hn'")
        with pytest.raises(PermanentJobError, match="Unknown adapter"):
            await fetch_source(ctx, "hn", adapters)  # type: ignore[arg-type]
        source = SourcesRepo(database).get("hn")
        assert source is not None
        assert source.status == "dead"
        assert source.last_error is not None and "Unknown adapter" in source.last_error
        schedule = SchedulesRepo(database).get(source_poll_schedule_id("hn"))
        assert schedule is not None and schedule.enabled is False
    finally:
        await http.aclose()


async def test_fetch_source_github_releases_end_to_end(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(
        settings,
        tmp_path,
        [
            {
                "id": "gh",
                "title": "GitHub",
                "adapter": "github_releases",
                "endpoint": "https://api.github.com/repos/owner/repo",
                "poll_interval": "6h",
                "options": {"token_env": None, "include_prereleases": False, "max_pages": 2},
            }
        ],
    )
    assert sync_sources(cfg, database, now=T0).created == 1
    release = {
        "id": 101,
        "tag_name": "v1.2.3",
        "name": "Release 1.2.3",
        "html_url": "https://github.com/owner/repo/releases/tag/v1.2.3",
        "body": "Changes",
        "draft": False,
        "prerelease": False,
        "author": {"login": "octocat"},
        "published_at": "2026-12-20T06:00:00Z",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/owner/repo/releases"
        return httpx.Response(200, json=[release], headers={"ETag": '"gh1"'})

    clock = FakeClock(T0)
    http = AsyncHttpClient(settings, transport=httpx.MockTransport(handler))
    ctx = DummyContext(settings, database, clock, http)
    try:
        await fetch_source(ctx, "gh", build_default_adapters())  # type: ignore[arg-type]
        with database.read() as conn:
            row = conn.execute("SELECT * FROM raw_items").fetchone()
        assert row is not None
        assert row["external_id"] == "101"
        assert row["title"] == "Release 1.2.3"
        assert row["author"] == "octocat"
        assert json.loads(str(row["raw_payload"]))["payload"]["tag_name"] == "v1.2.3"
        source = SourcesRepo(database).get("gh")
        assert source is not None
        assert source.etag == '"gh1"'
        assert source.status == "ok"
    finally:
        await http.aclose()


async def test_dry_run_does_not_mutate(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1
    sources_before = SourcesRepo(database).get("hn")
    assert sources_before is not None
    schedules_before = SchedulesRepo(database).get(source_poll_schedule_id("hn"))
    assert schedules_before is not None

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=_feed("g1", "Dry title"), headers={"ETag": "dry"})

    http = AsyncHttpClient(settings, transport=httpx.MockTransport(handler))
    try:
        result = await dry_run_source(db=database, source_id="hn", http=http)
        assert result.source_id == "hn"
        assert result.not_modified is False
        assert result.entries_count == 1
        assert result.sample == (("Dry title", "https://example.com/post-1"),)
        assert RawItemsRepo(database).known_external_ids("hn") == frozenset()
        sources_after = SourcesRepo(database).get("hn")
        assert sources_after is not None
        assert sources_after.etag is None
        assert sources_after.last_success_at is None
        schedules_after = SchedulesRepo(database).get(source_poll_schedule_id("hn"))
        assert schedules_after is not None
        assert schedules_after.next_run_at == schedules_before.next_run_at
        assert sources_after.updated_at == sources_before.updated_at

        with pytest.raises(ConfigError, match="Source not found"):
            await dry_run_source(db=database, source_id="missing", http=http)
    finally:
        await http.aclose()
