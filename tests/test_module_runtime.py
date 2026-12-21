from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict
from typer.testing import CliRunner

from radar.app import create_app
from radar.core.config import Settings
from radar.core.contracts import HandlerSpec, JobContext, Module, ScheduleSpec
from radar.core.db import Database
from radar.core.doctor import check_module_schemas, run_doctor
from radar.core.errors import ConfigError
from radar.core.migrations import applied_versions, apply_pending
from radar.core.modules import LoadedModules
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.runtime import build_registry, ensure_schema_ready, serve_async
from radar.core.timeutil import now_utc
from tests.helpers import wait_until

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


class EmptyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _module_assets(tmp_path: Path) -> tuple[Path, Path]:
    migrations = tmp_path / "testmod_migrations"
    migrations.mkdir()
    (migrations / "0001_testmod.sql").write_text(
        "CREATE TABLE mod_testmod_items (id INTEGER PRIMARY KEY, note TEXT NOT NULL);\n",
        encoding="utf-8",
    )
    templates = tmp_path / "testmod_templates"
    templates.mkdir()
    (templates / "hello.j2").write_text("Hello {{ who }}!\n", encoding="utf-8")
    return migrations, templates


def _fake_module(tmp_path: Path, calls: list[int] | None = None) -> Module:
    migrations, templates = _module_assets(tmp_path)
    recorded = calls if calls is not None else []

    async def write_note(ctx: JobContext, payload: EmptyPayload) -> None:
        del payload
        recorded.append(ctx.job_id)
        ctx.vault.write_machine_file(
            owner="module:testmod",
            path="_machine/testmod.md",
            template="testmod:hello.j2",
            context={"who": "Radar"},
            frontmatter={"type": "testmod-note", "generator": "testmod"},
        )

    handler = HandlerSpec(
        type="testmod.write_note",
        payload_model=EmptyPayload,
        run=write_note,
        concurrency_group="default",
        timeout_seconds=30,
        max_attempts=1,
    )
    schedule = ScheduleSpec(
        id="testmod.every_minute",
        job_type="testmod.write_note",
        kind="interval",
        interval_seconds=60,
        timezone="UTC",
        payload={},
    )
    return Module(
        name="testmod",
        migrations_dir=migrations,
        handlers=(handler,),
        schedules=(schedule,),
        templates_dir=templates,
    )


def test_build_registry_registers_module_handlers_and_rejects_duplicates(
    tmp_path: Path,
) -> None:
    module = _fake_module(tmp_path)
    loaded = LoadedModules.from_modules([module])
    registry = build_registry(loaded)
    assert registry.get("testmod.write_note") is not None
    assert registry.get("core.noop") is not None
    assert registry.get("core.fetch_source") is not None

    clash = Module(
        name="clash",
        handlers=(
            HandlerSpec(
                type="core.noop",
                payload_model=EmptyPayload,
                run=module.handlers[0].run,
            ),
        ),
    )
    bad_loaded = LoadedModules.from_modules([clash])
    with pytest.raises(ConfigError, match="Cannot register module handler"):
        build_registry(bad_loaded)


def test_module_migrations_schema_checks_and_runtime_readiness(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    module = _fake_module(tmp_path)
    loaded = LoadedModules.from_modules([module])
    migrations_dir = module.migrations_dir
    assert migrations_dir is not None

    # Before migration the module schema check fails and runtime refuses to start.
    pending = check_module_schemas(database, loaded)
    assert len(pending) == 1
    assert pending[0].name == "schema:module:testmod"
    assert pending[0].status == "error"
    assert "pending migration" in pending[0].detail
    with pytest.raises(ConfigError, match="pending migration"):
        ensure_schema_ready(settings, database, loaded)
    doctor_checks = run_doctor(settings, database, modules=loaded)
    by_name = {check.name: check for check in doctor_checks}
    assert by_name["schema:module:testmod"].status == "error"

    # Apply the module migration with its own scope.
    applied = apply_pending(database, migrations_dir, scope="module:testmod")
    assert [(m.scope, m.version, m.name) for m in applied] == [("module:testmod", 1, "testmod")]
    assert set(applied_versions(database, "module:testmod")) == {1}
    with database.read() as conn:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mod_testmod_items'"
        ).fetchone()
    assert table is not None

    checks = check_module_schemas(database, loaded)
    assert checks[0].status == "ok"
    assert checks[0].detail == "module testmod schema version 1"
    ensure_schema_ready(settings, database, loaded)
    doctor_checks = run_doctor(settings, database, modules=loaded)
    by_name = {check.name: check for check in doctor_checks}
    assert by_name["schema:module:testmod"].status == "ok"


async def test_serve_async_runs_module_handler_schedule_and_template(
    settings: Settings, database: Database, tmp_path: Path
) -> None:
    calls: list[int] = []
    module = _fake_module(tmp_path, calls)
    loaded = LoadedModules.from_modules([module])
    migrations_dir = module.migrations_dir
    assert migrations_dir is not None
    apply_pending(database, migrations_dir, scope="module:testmod")

    schedule_spec = module.schedules[0]
    due = now_utc() - timedelta(seconds=1)
    SchedulesRepo(database).insert(
        spec=schedule_spec,
        owner="module:testmod",
        next_run_at=due,
        now=due - timedelta(seconds=1),
    )
    fast = settings.model_copy(update={"scheduler_tick_seconds": 0.05})
    stop = asyncio.Event()
    task = asyncio.create_task(serve_async(fast, stop_event=stop, modules=loaded))
    try:
        await wait_until(lambda: len(calls) == 1, timeout=4.0)
        target = settings.vault_root / "_machine/testmod.md"
        await wait_until(target.is_file, timeout=2.0)
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=4.0)

    text = target.read_text(encoding="utf-8")
    assert "type: testmod-note\n" in text
    assert text.endswith("---\nHello Radar!\n") or "Hello Radar!\n" in text
    with database.read() as conn:
        row = conn.execute(
            "SELECT owner, kind FROM artifacts WHERE path = ?", ("_machine/testmod.md",)
        ).fetchone()
        job = conn.execute(
            "SELECT type, status FROM jobs WHERE type = ?", ("testmod.write_note",)
        ).fetchone()
    assert row is not None
    assert row["owner"] == "module:testmod"
    assert row["kind"] == "machine"
    assert job is not None and job["status"] == "done"

    schedule = SchedulesRepo(database).get("testmod.every_minute")
    assert schedule is not None
    assert schedule.owner == "module:testmod"
    assert schedule.enabled is True


async def test_serve_async_disables_orphan_schedules_and_cancels_jobs(
    settings: Settings, database: Database
) -> None:
    now = now_utc()
    old_spec = ScheduleSpec(
        id="oldmodule.task",
        job_type="oldmodule.job",
        kind="interval",
        interval_seconds=3600,
        timezone="UTC",
        payload={},
    )
    SchedulesRepo(database).insert(
        spec=old_spec,
        owner="module:oldmodule",
        next_run_at=now + timedelta(hours=1),
        now=now,
    )
    repo = JobsRepo(database)
    old_job = repo.enqueue(
        type="oldmodule.job",
        run_after=now + timedelta(hours=1),
        now=now,
    )
    core_job = repo.enqueue(
        type="core.noop",
        run_after=now + timedelta(hours=1),
        now=now,
    )
    assert old_job is not None and core_job is not None

    fast = settings.model_copy(update={"scheduler_tick_seconds": 0.05})
    stop = asyncio.Event()
    task = asyncio.create_task(serve_async(fast, stop_event=stop, modules=LoadedModules()))
    try:
        await asyncio.sleep(0.2)
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=4.0)

    old_schedule = SchedulesRepo(database).get("oldmodule.task")
    assert old_schedule is not None
    assert old_schedule.enabled is False
    old_row = repo.get(old_job)
    assert old_row is not None
    assert old_row.status == "cancelled"
    assert old_row.cancel_reason == "handler not registered"
    assert old_row.finished_at is not None
    core_row = repo.get(core_job)
    assert core_row is not None
    assert core_row.status == "queued"


def test_cli_db_upgrade_status_and_doctor_with_modules(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _fake_module(tmp_path)
    loaded = LoadedModules.from_modules([module])
    vault = tmp_path / "vault_cli"
    vault.mkdir()
    data = tmp_path / "data_cli"
    monkeypatch.setenv("RADAR_DATA_DIR", str(data))
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(vault))
    monkeypatch.setenv("RADAR_MIGRATIONS_DIR", str(MIGRATIONS_DIR))
    monkeypatch.setenv("RADAR_SOURCES_FILE", str(tmp_path / "sources.yaml"))
    monkeypatch.setenv("RADAR_MODULES_FILE", str(tmp_path / "modules.yaml"))
    monkeypatch.setenv("RADAR_WORKER_ID", "test-worker")
    app = create_app(module_loader=lambda cfg: loaded)
    runner = CliRunner()
    db_path = data / "radar.db"

    upgrade = runner.invoke(app, ["db", "upgrade"])
    assert upgrade.exit_code == 0, upgrade.output
    assert "core:1" in upgrade.output
    assert "module:testmod:1 (testmod)" in upgrade.output

    db = Database(db_path)
    with db.read() as conn:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mod_testmod_items'"
        ).fetchone()
    assert table is not None

    status_json = runner.invoke(app, ["db", "status", "--json"])
    assert status_json.exit_code == 0, status_json.output
    payload = json.loads(status_json.output)
    assert payload["current"] is True
    assert payload["modules"]["testmod"]["current"] is True
    assert len(payload["modules"]["testmod"]["applied"]) == 1

    status_text = runner.invoke(app, ["db", "status"])
    assert status_text.exit_code == 0, status_text.output
    assert "module testmod: applied=1" in status_text.output

    doctor = runner.invoke(app, ["doctor", "--json"])
    assert doctor.exit_code == 0, doctor.output
    checks = {check["name"]: check for check in json.loads(doctor.output)}
    assert checks["schema:module:testmod"]["status"] == "ok"

    enqueued = runner.invoke(app, ["jobs", "enqueue", "testmod.write_note"])
    assert enqueued.exit_code == 0, enqueued.output
    assert "Enqueued job" in enqueued.output

    now = now_utc()
    SchedulesRepo(Database(db_path)).insert(
        spec=module.schedules[0],
        owner="module:testmod",
        next_run_at=now + timedelta(hours=1),
        now=now,
    )
    scheduled = runner.invoke(app, ["schedule", "run-now", "testmod.every_minute"])
    assert scheduled.exit_code == 0, scheduled.output
    assert "Enqueued job" in scheduled.output
    assert "testmod.write_note" in scheduled.output

    unknown = runner.invoke(app, ["jobs", "enqueue", "nope.job"])
    assert unknown.exit_code == 1


def test_cli_reports_module_loader_config_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = tmp_path / "vault_err"
    vault.mkdir()
    monkeypatch.setenv("RADAR_DATA_DIR", str(tmp_path / "data_err"))
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(vault))
    monkeypatch.setenv("RADAR_MIGRATIONS_DIR", str(MIGRATIONS_DIR))

    def broken_loader(cfg: Settings) -> LoadedModules:
        del cfg
        raise ConfigError("broken modules.yaml")

    app = create_app(module_loader=broken_loader)
    result = CliRunner().invoke(app, ["db", "upgrade"])
    assert result.exit_code == 1
    assert "Modules configuration error: broken modules.yaml" in result.output
