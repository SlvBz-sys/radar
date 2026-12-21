from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from radar.app import create_app
from radar.core.collect.config import SourcesFile
from radar.core.collect.fetch import source_poll_schedule_id
from radar.core.collect.vault_sources import (
    SOURCES_NOTE_END,
    SOURCES_NOTE_START,
    load_sources_note,
    render_sources_note,
    write_sources_note,
)
from radar.core.collect.vault_sync import (
    REMOVAL_GRACE_SCANS,
    PendingRemoval,
    sources_sync_state,
    sync_vault_sources,
)
from radar.core.config import Settings
from radar.core.constants import SOURCES_STATUS_SIGNATURE_KEY
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.maintenance import (
    SOURCES_STATUS_NOTE_PATH,
    EmptyPayload,
    build_core_schedules,
    handle_sync_sources,
)
from radar.core.repositories.artifacts import ArtifactsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.repositories.sources import SourcesRepo
from radar.core.runtime import build_registry, serve_async
from radar.core.timeutil import format_utc, now_utc
from radar.core.vault.formatter import VaultFormatter
from tests.helpers import FakeClock, StubHttpClient, wait_until

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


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
        "poll_interval": "12h",
        "tags": ["devops"],
        "enabled": True,
        "options": {
            "include_prereleases": False,
            "max_pages": 2,
            "token_env": "GITHUB_TOKEN",
        },
    }
    source.update(overrides)
    return source


def _render(sources: list[dict[str, Any]]) -> str:
    parsed = SourcesFile.model_validate({"version": 1, "sources": sources})
    return render_sources_note(parsed)


def _write_note(settings: Settings, sources: list[dict[str, Any]]) -> Path:
    path = settings.resolved_sources_note
    path.write_text(_render(sources), encoding="utf-8")
    return path


def _ctx(
    settings: Settings,
    database: Database,
    clock: FakeClock,
) -> RuntimeJobContext:
    return RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=clock,
        db=database,
        http=StubHttpClient(),
        vault=VaultFormatter(settings, database),
        log=get_logger("test.sources_vault"),
    )


def test_render_and_load_sources_note_roundtrip(settings: Settings) -> None:
    path = _write_note(settings, [_rss(), _github()])
    text = path.read_text(encoding="utf-8")
    assert SOURCES_NOTE_START in text
    assert SOURCES_NOTE_END in text
    assert "```yaml" in text
    assert "https://news.ycombinator.com" not in text

    loaded = load_sources_note(path)
    assert [source.id for source in loaded.sources] == ["hn", "gh"]
    hn, gh = loaded.sources
    assert hn.adapter == "rss"
    assert hn.poll_interval == "30m"
    assert hn.tags == ["ai"]
    assert gh.adapter == "github_releases"
    options = gh.model_dump(mode="json")["options"]
    assert options["max_pages"] == 2

    # Free-form text outside the markers is ignored.
    path.write_text(
        "# My notes\n\nSome prose with ```yaml\nignored: true\n```\n\n" + text,
        encoding="utf-8",
    )
    reloaded = load_sources_note(path)
    assert [source.id for source in reloaded.sources] == ["hn", "gh"]


def test_render_empty_sources_is_explicit() -> None:
    text = render_sources_note(SourcesFile(version=1, sources=[]))
    assert "sources: []" in text


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("no markers here", "exactly one pair of markers"),
        (
            f"{SOURCES_NOTE_START}\n```yaml\nversion: 1\nsources: []\n```\n",
            "exactly one pair of markers",
        ),
        (
            f"{SOURCES_NOTE_END}\n```yaml\nversion: 1\nsources: []\n```\n{SOURCES_NOTE_START}\n",
            "must come before end marker",
        ),
        (
            f"{SOURCES_NOTE_START}\nno fence\n{SOURCES_NOTE_END}\n",
            "no ```yaml block",
        ),
        (
            f"{SOURCES_NOTE_START}\n```yaml\nversion: 1\n{SOURCES_NOTE_END}\n",
            "not closed",
        ),
        (
            f"{SOURCES_NOTE_START}\n```yaml\n\n```\n{SOURCES_NOTE_END}\n",
            "YAML block is empty",
        ),
        (
            f"{SOURCES_NOTE_START}\n```yaml\nsources: [\n```\n{SOURCES_NOTE_END}\n",
            "Invalid YAML",
        ),
        (
            f"{SOURCES_NOTE_START}\n```yaml\n- just\n- list\n```\n{SOURCES_NOTE_END}\n",
            "must be a mapping",
        ),
        (
            f"{SOURCES_NOTE_START}\n```yaml\nversion: 1\n```\n{SOURCES_NOTE_END}\n",
            "must contain a 'sources' list",
        ),
        (
            f"{SOURCES_NOTE_START}\n```yaml\nversion: 1\nsources:\n"
            f"  - {{id: hn, title: HN, adapter: rss, endpoint: 'https://e.example/f', "
            f"poll_interval: 1m}}\n```\n{SOURCES_NOTE_END}\n",
            "Invalid sources note",
        ),
    ],
)
def test_load_sources_note_errors(tmp_path: Path, text: str, match: str) -> None:
    path = tmp_path / "bad.md"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_sources_note(path)


def test_load_sources_note_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "nope.md"
    with pytest.raises(ConfigError, match="Sources note not found"):
        load_sources_note(missing)


def test_write_sources_note_refuses_overwrite_and_symlink(tmp_path: Path) -> None:
    parsed = SourcesFile.model_validate({"version": 1, "sources": [_rss()]})
    target = tmp_path / "_sources.md"
    write_sources_note(target, parsed)
    assert "id: hn" in target.read_text(encoding="utf-8")
    with pytest.raises(ConfigError, match="already exists"):
        write_sources_note(target, parsed)

    updated = SourcesFile.model_validate({"version": 1, "sources": [_rss(title="Updated")]})
    write_sources_note(target, updated, overwrite=True)
    assert "Updated" in target.read_text(encoding="utf-8")

    link = tmp_path / "link.md"
    link.symlink_to(target)
    with pytest.raises(ConfigError, match="symlink"):
        write_sources_note(link, updated, overwrite=True)


def test_sync_vault_sources_creates_and_preserves_state(
    settings: Settings, database: Database
) -> None:
    _write_note(settings, [_rss(), _github()])
    outcome = sync_vault_sources(settings, database, now=T0)
    assert outcome.error is None
    assert outcome.report is not None
    assert outcome.pending_removals == ()
    assert outcome.report.created == 2
    assert sources_sync_state(database) == {"missing_counts": {}, "last_error": None}

    repo = SourcesRepo(database)
    schedules = SchedulesRepo(database)
    assert repo.record_success("hn", etag='"e1"', last_modified="LM", cursor={"next": 1}, now=T0)
    custom_next = T0 + timedelta(hours=2)
    assert schedules.reschedule(source_poll_schedule_id("hn"), custom_next, now=T0)

    again = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=1))
    assert again.report is not None
    assert again.report.unchanged == 2
    hn = repo.get("hn")
    assert hn is not None
    assert hn.etag == '"e1"'
    assert hn.cursor == {"next": 1}
    schedule = schedules.get(source_poll_schedule_id("hn"))
    assert schedule is not None and schedule.next_run_at == custom_next

    _write_note(settings, [_rss(endpoint="https://example.org/new"), _github()])
    changed = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=2))
    assert changed.report is not None
    assert changed.report.updated == 1
    hn2 = repo.get("hn")
    assert hn2 is not None
    assert hn2.endpoint == "https://example.org/new"
    assert hn2.etag is None
    assert hn2.status == "ok"


def test_sync_vault_sources_invalid_note_keeps_database_and_reports_error(
    settings: Settings, database: Database
) -> None:
    note = _write_note(settings, [_rss()])
    first = sync_vault_sources(settings, database, now=T0)
    assert first.report is not None and first.report.created == 1
    repo = SourcesRepo(database)

    note.write_text(
        f"{SOURCES_NOTE_START}\n```yaml\nversion: 1\nsources: [\n```\n{SOURCES_NOTE_END}\n",
        encoding="utf-8",
    )
    bad = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=1))
    assert bad.report is None
    assert bad.error is not None
    assert "Invalid YAML" in bad.error
    state_error = sources_sync_state(database)["last_error"]
    assert isinstance(state_error, str) and "Invalid YAML" in state_error
    source = repo.get("hn")
    assert source is not None and source.endpoint == "https://example.com/feed"
    assert source.enabled is True

    note.unlink()
    missing = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=2))
    assert missing.error is not None and "not found" in missing.error
    source = repo.get("hn")
    assert source is not None and source.enabled is True

    _write_note(settings, [_rss(endpoint="https://example.net/fixed")])
    fixed = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=3))
    assert fixed.error is None
    assert fixed.report is not None and fixed.report.updated == 1
    assert sources_sync_state(database) == {"missing_counts": {}, "last_error": None}
    source = repo.get("hn")
    assert source is not None and source.endpoint == "https://example.net/fixed"


def test_sync_vault_sources_removal_grace_and_reenable(
    settings: Settings, database: Database
) -> None:
    _write_note(settings, [_rss(), _github()])
    assert sync_vault_sources(settings, database, now=T0).report is not None
    repo = SourcesRepo(database)
    schedules = SchedulesRepo(database)
    assert repo.record_success("gh", etag='"gh1"', last_modified=None, cursor={}, now=T0)

    # Remove gh from the note: first valid scan only marks it as pending removal.
    _write_note(settings, [_rss()])
    first = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=1))
    assert first.report is not None
    assert first.report.disabled == 0
    assert first.pending_removals == (PendingRemoval(id="gh", count=1),)
    assert REMOVAL_GRACE_SCANS == 2
    gh = repo.get("gh")
    assert gh is not None
    assert gh.enabled is True
    assert gh.etag == '"gh1"'
    assert sources_sync_state(database)["missing_counts"] == {"gh": 1}
    schedule = schedules.get(source_poll_schedule_id("gh"))
    assert schedule is not None and schedule.enabled is True

    # Second valid scan without gh disables it and its schedule; raw history is untouched.
    second = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=2))
    assert second.report is not None
    assert second.report.disabled == 1
    assert second.pending_removals == ()
    gh2 = repo.get("gh")
    assert gh2 is not None
    assert gh2.enabled is False
    assert gh2.status == "disabled"
    schedule = schedules.get(source_poll_schedule_id("gh"))
    assert schedule is not None and schedule.enabled is False
    assert sources_sync_state(database)["missing_counts"] == {}

    # Re-adding the source re-enables it and resets failures.
    _write_note(settings, [_rss(), _github()])
    third = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=3))
    assert third.report is not None
    assert third.report.updated == 1
    gh3 = repo.get("gh")
    assert gh3 is not None
    assert gh3.enabled is True
    assert gh3.status == "ok"
    schedule = schedules.get(source_poll_schedule_id("gh"))
    assert schedule is not None and schedule.enabled is True


def test_sync_vault_sources_pending_removal_survives_invalid_note(
    settings: Settings, database: Database
) -> None:
    _write_note(settings, [_rss(), _github()])
    assert sync_vault_sources(settings, database, now=T0).report is not None
    _write_note(settings, [_rss()])
    pending = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=1))
    assert pending.pending_removals == (PendingRemoval(id="gh", count=1),)
    note = settings.resolved_sources_note
    note.write_text("broken", encoding="utf-8")
    invalid = sync_vault_sources(settings, database, now=T0 + timedelta(minutes=2))
    assert invalid.error is not None
    # Invalid scans do not count toward removal.
    assert invalid.pending_removals == (PendingRemoval(id="gh", count=1),)
    assert SourcesRepo(database).get("gh") is not None
    gh = SourcesRepo(database).get("gh")
    assert gh is not None and gh.enabled is True


async def test_handle_sync_sources_writes_status_note_only_on_change(
    settings: Settings, database: Database
) -> None:
    _write_note(settings, [_rss(), _github()])
    clock = FakeClock(T0)
    ctx = _ctx(settings, database, clock)
    await handle_sync_sources(ctx, EmptyPayload())

    target = settings.vault_root / SOURCES_STATUS_NOTE_PATH
    text = target.read_text(encoding="utf-8")
    assert text.startswith(
        "---\ntype: radar-sources\ngenerator: radar\nowner: core\ngenerated_at: "
    )
    assert "- note: `_sources.md`" in text
    assert "- status: OK" in text
    assert "- created: 2" in text
    assert "- pending removals: none" in text
    assert "- **hn** — ok, enabled=yes, failures=0, last_success=never" in text
    assert "- **gh** — ok, enabled=yes, failures=0, last_success=never" in text
    assert "\n- **hn**" in text and "\n- **gh**" in text

    row = ArtifactsRepo(database).get(SOURCES_STATUS_NOTE_PATH)
    assert row is not None
    assert row.owner == "core"
    assert row.kind == "machine"
    assert row.template == "core:sources_note.md.j2"
    assert row.updated_at is None
    assert KvRepo(database).get_json(SOURCES_STATUS_SIGNATURE_KEY) is not None

    # Second run has the same snapshot but reports unchanged=2: report changes once.
    clock.set(T0 + timedelta(minutes=1))
    await handle_sync_sources(ctx, EmptyPayload())
    text2 = target.read_text(encoding="utf-8")
    assert "- unchanged: 2" in text2
    assert format_utc(T0 + timedelta(minutes=1)) in text2
    row = ArtifactsRepo(database).get(SOURCES_STATUS_NOTE_PATH)
    assert row is not None and row.updated_at is not None

    # Third run with identical report and source state does not rewrite the file.
    clock.set(T0 + timedelta(minutes=2))
    await handle_sync_sources(ctx, EmptyPayload())
    assert target.read_text(encoding="utf-8") == text2

    # A runtime status change updates the machine file.
    SourcesRepo(database).record_failure(
        "hn", error="HTTP 503 boom", status="degraded", now=T0 + timedelta(minutes=3)
    )
    clock.set(T0 + timedelta(minutes=3))
    await handle_sync_sources(ctx, EmptyPayload())
    text3 = target.read_text(encoding="utf-8")
    assert text3 != text2
    assert "- **hn** — degraded, enabled=yes, failures=1" in text3
    assert "HTTP 503 boom" in text3
    assert format_utc(T0 + timedelta(minutes=3)) in text3

    # An invalid note is reported in the status note without breaking the job.
    settings.resolved_sources_note.write_text("broken", encoding="utf-8")
    clock.set(T0 + timedelta(minutes=4))
    await handle_sync_sources(ctx, EmptyPayload())
    text4 = target.read_text(encoding="utf-8")
    assert "- status: ERROR" in text4
    assert "exactly one pair of markers" in text4
    assert "- not applied" in text4
    assert SourcesRepo(database).get("hn") is not None

    # Pending removal is visible until the second valid scan.
    _write_note(settings, [_rss()])
    clock.set(T0 + timedelta(minutes=5))
    await handle_sync_sources(ctx, EmptyPayload())
    text5 = target.read_text(encoding="utf-8")
    assert "- status: OK" in text5
    assert "`gh` — scan 1/2" in text5
    clock.set(T0 + timedelta(minutes=6))
    await handle_sync_sources(ctx, EmptyPayload())
    text6 = target.read_text(encoding="utf-8")
    assert "- **gh** — disabled, enabled=no" in text6
    assert "- disabled: 1" in text6


def test_registry_contains_sync_sources_handler() -> None:
    registry = build_registry()
    spec = registry.get("core.sync_sources")
    assert spec is not None
    assert spec.concurrency_group == "maintenance"


async def test_serve_async_runs_scheduled_sources_sync(
    settings: Settings, database: Database
) -> None:
    _write_note(settings, [_rss()])
    now = now_utc()
    sync_spec = next(
        spec for spec in build_core_schedules(settings.timezone) if spec.id == "core.sync_sources"
    )
    SchedulesRepo(database).insert(
        spec=sync_spec,
        owner="core",
        next_run_at=now - timedelta(seconds=1),
        now=now - timedelta(seconds=2),
    )
    fast = settings.model_copy(update={"scheduler_tick_seconds": 0.05})
    stop = asyncio.Event()
    task = asyncio.create_task(serve_async(fast, stop_event=stop))
    try:
        await wait_until(
            lambda: SourcesRepo(database).get("hn") is not None,
            timeout=4.0,
        )
        source = SourcesRepo(database).get("hn")
        assert source is not None and source.enabled is True
        await wait_until(
            lambda: (settings.vault_root / SOURCES_STATUS_NOTE_PATH).is_file(),
            timeout=2.0,
        )
        assert "- status: OK" in (settings.vault_root / SOURCES_STATUS_NOTE_PATH).read_text(
            encoding="utf-8"
        )
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=4.0)


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    vault = tmp_path / "vault"
    vault.mkdir()
    data = tmp_path / "data"
    sources_file = tmp_path / "sources.yaml"
    monkeypatch.setenv("RADAR_DATA_DIR", str(data))
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(vault))
    monkeypatch.setenv("RADAR_MIGRATIONS_DIR", str(MIGRATIONS_DIR))
    monkeypatch.setenv("RADAR_SOURCES_FILE", str(sources_file))
    monkeypatch.setenv("RADAR_WORKER_ID", "test-worker")
    return {
        "data": str(data),
        "vault": str(vault),
        "sources_file": str(sources_file),
    }


def _invoke(args: list[str]):  # type: ignore[no-untyped-def]
    return CliRunner().invoke(create_app(), args)


def test_cli_export_vault_and_sync_pending_removal(cli_env: dict[str, str]) -> None:
    Path(cli_env["sources_file"]).write_text(
        yaml.safe_dump({"version": 1, "sources": [_rss(), _github()]}),
        encoding="utf-8",
    )
    assert _invoke(["db", "upgrade"]).exit_code == 0

    exported = _invoke(["sources", "export-vault"])
    assert exported.exit_code == 0, exported.output
    assert "Exported 2 source(s)" in exported.output
    note = Path(cli_env["vault"]) / "_sources.md"
    assert note.is_file()
    assert "id: gh" in note.read_text(encoding="utf-8")

    again = _invoke(["sources", "export-vault"])
    assert again.exit_code == 1
    assert "already exists" in again.output
    forced = _invoke(["sources", "export-vault", "--force"])
    assert forced.exit_code == 0, forced.output

    synced = _invoke(["sources", "sync"])
    assert synced.exit_code == 0, synced.output
    assert "created=2 updated=0 disabled=0 unchanged=0" in synced.output

    note.write_text(_render([_rss()]), encoding="utf-8")
    pending = _invoke(["sources", "sync"])
    assert pending.exit_code == 0, pending.output
    assert "disabled=0" in pending.output
    assert "Pending removals" in pending.output
    assert "gh (1/2)" in pending.output

    removed = _invoke(["sources", "sync"])
    assert removed.exit_code == 0, removed.output
    assert "disabled=1" in removed.output
    source = SourcesRepo(Database(Path(cli_env["data"]) / "radar.db")).get("gh")
    assert source is not None and source.enabled is False
    assert "Pending removals" not in removed.output


def test_cli_sync_invalid_note_fails_without_touching_db(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    note = Path(cli_env["vault"]) / "_sources.md"
    note.write_text(_render([_rss()]), encoding="utf-8")
    assert _invoke(["sources", "sync"]).exit_code == 0

    note.write_text("not valid note", encoding="utf-8")
    result = _invoke(["sources", "sync"])
    assert result.exit_code == 1
    assert "Sources sync failed" in result.output
    db = Database(Path(cli_env["data"]) / "radar.db")
    source = SourcesRepo(db).get("hn")
    assert source is not None and source.enabled is True
    assert sources_sync_state(db)["last_error"] is not None
