from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from radar.core.collect.fetch import FETCH_SOURCE_JOB_TYPE, source_poll_schedule_id
from radar.core.collect.sync import SyncReport, enable_source, sync_sources
from radar.core.config import Settings
from radar.core.contracts import RawEntry
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.jitter import deterministic_jitter
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.repositories.sources import SourcesRepo
from radar.core.timeutil import format_utc

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)


def _rss(id_: str = "hn", **overrides: Any) -> dict[str, Any]:
    source: dict[str, Any] = {
        "id": id_,
        "title": "Hacker News",
        "adapter": "rss",
        "endpoint": "https://example.com/feed",
        "poll_interval": "30m",
        "tags": ["ai"],
        "enabled": True,
    }
    source.update(overrides)
    return source


def _github(id_: str = "gh", **overrides: Any) -> dict[str, Any]:
    source: dict[str, Any] = {
        "id": id_,
        "title": "GitHub releases",
        "adapter": "github_releases",
        "endpoint": "https://api.github.com/repos/owner/repo",
        "poll_interval": "6h",
        "enabled": True,
        "options": {"include_prereleases": False, "max_pages": 2, "token_env": "GITHUB_TOKEN"},
    }
    source.update(overrides)
    return source


def _cfg(settings: Settings, tmp_path: Path, sources: list[dict[str, Any]]) -> Settings:
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "sources": sources}), encoding="utf-8")
    return settings.model_copy(update={"sources_file": path})


def test_sync_creates_sources_and_schedules(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss(), _github()])
    report = sync_sources(cfg, database, now=T0)
    assert report == SyncReport(created=2, updated=0, disabled=0, unchanged=0)

    sources = {row.id: row for row in SourcesRepo(database).list()}
    assert set(sources) == {"hn", "gh"}
    hn = sources["hn"]
    assert hn.title == "Hacker News"
    assert hn.adapter == "rss"
    assert hn.endpoint == "https://example.com/feed"
    assert hn.poll_interval_seconds == 1800
    assert hn.tags == ("ai",)
    assert hn.options == {}
    assert hn.enabled is True
    assert hn.status == "ok"
    assert hn.etag is None and hn.last_modified is None and hn.cursor == {}
    assert hn.consecutive_failures == 0
    assert hn.last_error is None
    assert hn.created_at == T0 and hn.updated_at == T0

    gh = sources["gh"]
    assert gh.adapter == "github_releases"
    assert gh.poll_interval_seconds == 21600
    assert gh.options == {
        "include_prereleases": False,
        "max_pages": 2,
        "token_env": "GITHUB_TOKEN",
    }

    schedules = {row.id: row for row in SchedulesRepo(database).list()}
    assert set(schedules) == {"source.poll:hn", "source.poll:gh"}
    for source_id, interval in (("hn", 1800), ("gh", 21600)):
        schedule_id = source_poll_schedule_id(source_id)
        row = schedules[schedule_id]
        assert row.owner == "core"
        assert row.job_type == FETCH_SOURCE_JOB_TYPE
        assert row.payload() == {"source_id": source_id}
        assert row.kind == "interval"
        assert row.interval_seconds == interval
        assert row.timezone == settings.timezone
        assert row.misfire_policy == "coalesce"
        assert row.enabled is True
        offset = deterministic_jitter(schedule_id, int(interval * 0.1))
        assert row.next_run_at == T0 + timedelta(seconds=offset)


def test_sync_unchanged_preserves_runtime_state(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss(), _github()])
    assert sync_sources(cfg, database, now=T0).created == 2

    sources_repo = SourcesRepo(database)
    schedules_repo = SchedulesRepo(database)
    assert sources_repo.record_success(
        "hn",
        etag='"e1"',
        last_modified="LM",
        cursor={"next": 3},
        now=T0 + timedelta(minutes=5),
    )
    custom_next = T0 + timedelta(hours=2)
    assert schedules_repo.reschedule("source.poll:hn", custom_next, now=T0)

    report = sync_sources(cfg, database, now=T0 + timedelta(hours=1))
    assert report == SyncReport(created=0, updated=0, disabled=0, unchanged=2)

    hn = sources_repo.get("hn")
    assert hn is not None
    assert hn.etag == '"e1"'
    assert hn.last_modified == "LM"
    assert hn.cursor == {"next": 3}
    assert hn.last_success_at == T0 + timedelta(minutes=5)
    schedule = schedules_repo.get("source.poll:hn")
    assert schedule is not None
    assert schedule.next_run_at == custom_next
    assert schedule.enabled is True


def test_sync_endpoint_change_resets_state_and_reschedules(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1

    sources_repo = SourcesRepo(database)
    schedules_repo = SchedulesRepo(database)
    assert sources_repo.record_success(
        "hn", etag='"e1"', last_modified="LM", cursor={"x": 1}, now=T0
    )
    assert sources_repo.record_failure("hn", error="bad", status="degraded", now=T0)

    cfg2 = _cfg(settings, tmp_path, [_rss(endpoint="https://example.org/new-feed")])
    later = T0 + timedelta(hours=1)
    report = sync_sources(cfg2, database, now=later)
    assert report == SyncReport(created=0, updated=1, disabled=0, unchanged=0)

    hn = sources_repo.get("hn")
    assert hn is not None
    assert hn.endpoint == "https://example.org/new-feed"
    assert hn.etag is None
    assert hn.last_modified is None
    assert hn.cursor == {}
    assert hn.consecutive_failures == 0
    assert hn.status == "ok"
    assert hn.last_error is None
    assert hn.updated_at == later

    schedule = schedules_repo.get("source.poll:hn")
    assert schedule is not None
    offset = deterministic_jitter("source.poll:hn", 180)
    assert schedule.next_run_at == later + timedelta(seconds=offset)
    assert schedule.enabled is True


def test_sync_poll_interval_change_updates_schedule(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1
    assert SourcesRepo(database).record_success(
        "hn", etag='"e1"', last_modified=None, cursor={}, now=T0
    )

    cfg2 = _cfg(settings, tmp_path, [_rss(poll_interval="1h")])
    later = T0 + timedelta(hours=2)
    report = sync_sources(cfg2, database, now=later)
    assert report.updated == 1

    hn = SourcesRepo(database).get("hn")
    assert hn is not None
    assert hn.poll_interval_seconds == 3600
    assert hn.etag is None  # reset on poll interval change

    schedule = SchedulesRepo(database).get("source.poll:hn")
    assert schedule is not None
    assert schedule.interval_seconds == 3600
    assert schedule.next_run_at == later + timedelta(
        seconds=deterministic_jitter("source.poll:hn", 360)
    )


def test_sync_disable_reenable_and_remove(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1
    sources_repo = SourcesRepo(database)
    schedules_repo = SchedulesRepo(database)
    # Add raw data to ensure disabling/removing never deletes it.
    RawItemsRepo(database).upsert_entries(
        "hn",
        [
            RawEntry(
                external_id="e1",
                url="https://example.com/1",
                title="One",
                summary=None,
                author=None,
                published_at=None,
                payload={"id": "e1"},
            )
        ],
        now=T0,
    )
    for _ in range(2):
        assert sources_repo.record_failure("hn", error="boom", status="degraded", now=T0)

    # Disable in YAML.
    disabled_cfg = _cfg(settings, tmp_path, [_rss(enabled=False)])
    report = sync_sources(disabled_cfg, database, now=T0 + timedelta(minutes=1))
    assert report == SyncReport(created=0, updated=1, disabled=0, unchanged=0)
    hn = sources_repo.get("hn")
    assert hn is not None
    assert hn.enabled is False
    assert hn.status == "disabled"
    assert hn.consecutive_failures == 2
    schedule = schedules_repo.get("source.poll:hn")
    assert schedule is not None and schedule.enabled is False

    # Sync again while still disabled: unchanged, schedule stays disabled.
    report = sync_sources(disabled_cfg, database, now=T0 + timedelta(minutes=2))
    assert report == SyncReport(created=0, updated=0, disabled=0, unchanged=1)

    # Re-enable: failures reset, status ok, schedule enabled at now + jitter.
    enabled_cfg = _cfg(settings, tmp_path, [_rss(enabled=True)])
    reenable_time = T0 + timedelta(hours=1)
    report = sync_sources(enabled_cfg, database, now=reenable_time)
    assert report == SyncReport(created=0, updated=1, disabled=0, unchanged=0)
    hn = sources_repo.get("hn")
    assert hn is not None
    assert hn.enabled is True
    assert hn.status == "ok"
    assert hn.consecutive_failures == 0
    assert hn.last_error is None
    schedule = schedules_repo.get("source.poll:hn")
    assert schedule is not None
    assert schedule.enabled is True
    assert schedule.next_run_at == reenable_time + timedelta(
        seconds=deterministic_jitter("source.poll:hn", 180)
    )

    # Remove from YAML: source kept but disabled; schedule disabled; raw items kept.
    empty_cfg = _cfg(settings, tmp_path, [])
    remove_time = T0 + timedelta(hours=2)
    report = sync_sources(empty_cfg, database, now=remove_time)
    assert report == SyncReport(created=0, updated=0, disabled=1, unchanged=0)
    hn = sources_repo.get("hn")
    assert hn is not None
    assert hn.enabled is False
    assert hn.status == "disabled"
    schedule = schedules_repo.get("source.poll:hn")
    assert schedule is not None and schedule.enabled is False
    assert RawItemsRepo(database).known_external_ids("hn") == frozenset({"e1"})

    # Second sync with still-empty config does not count it as disabled again.
    assert sync_sources(empty_cfg, database, now=remove_time).disabled == 0


def test_sync_invalid_config_leaves_database_unchanged(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1
    before_sources = [row.as_dict() for row in SourcesRepo(database).list()]
    before_schedules = [row.as_dict() for row in SchedulesRepo(database).list()]

    bad_path = tmp_path / "sources.yaml"
    bad_path.write_text("version: 1\nsources:\n  - id: hn\n    title: X\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        sync_sources(settings.model_copy(update={"sources_file": bad_path}), database, now=T0)

    assert [row.as_dict() for row in SourcesRepo(database).list()] == before_sources
    assert [row.as_dict() for row in SchedulesRepo(database).list()] == before_schedules

    missing = tmp_path / "missing.yaml"
    with pytest.raises(ConfigError, match="Cannot read sources config"):
        sync_sources(settings.model_copy(update={"sources_file": missing}), database, now=T0)


def test_sync_rolls_back_on_schedule_owner_conflict(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    now_s = format_utc(T0)
    with database.write() as conn:
        conn.execute(
            "INSERT INTO schedules (id, owner, job_type, payload_json, kind, interval_seconds, "
            "timezone, misfire_policy, grace_seconds, enabled, next_run_at, created_at, "
            "updated_at) VALUES ('source.poll:hn', 'module:other', 'other.job', '{}', "
            "'interval', 1800, 'UTC', 'coalesce', 300, 1, ?, ?, ?)",
            (now_s, now_s, now_s),
        )
    cfg = _cfg(settings, tmp_path, [_rss()])
    with pytest.raises(ConfigError, match="already owned"):
        sync_sources(cfg, database, now=T0)
    assert SourcesRepo(database).list() == []
    schedule = SchedulesRepo(database).get("source.poll:hn")
    assert schedule is not None
    assert schedule.owner == "module:other"


def test_enable_source_resets_dead_state_and_reschedules(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    cfg = _cfg(settings, tmp_path, [_rss()])
    assert sync_sources(cfg, database, now=T0).created == 1
    sources_repo = SourcesRepo(database)
    schedules_repo = SchedulesRepo(database)
    assert sources_repo.record_failure("hn", error="HTTP 404", status="dead", now=T0)
    assert schedules_repo.set_enabled("source.poll:hn", False, now=T0)

    later = T0 + timedelta(minutes=10)
    row = enable_source(database, "hn", now=later)
    assert row is not None
    assert row.enabled is True
    assert row.status == "ok"
    assert row.consecutive_failures == 0
    assert row.last_error is None
    assert row.updated_at == later

    schedule = schedules_repo.get("source.poll:hn")
    assert schedule is not None
    assert schedule.enabled is True
    assert schedule.next_run_at == later + timedelta(
        seconds=deterministic_jitter("source.poll:hn", 180)
    )
    assert enable_source(database, "missing", now=later) is None
