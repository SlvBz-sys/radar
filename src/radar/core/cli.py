"""Typer commands for the Radar core (config, db, doctor, health, serve, jobs, schedule)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, cast

import typer
from dotenv import load_dotenv
from pydantic import ValidationError

from radar.core.collect.config import load_sources_file
from radar.core.collect.dryrun import SourceTestResult, dry_run_source
from radar.core.collect.http import AsyncHttpClient
from radar.core.collect.sync import enable_source
from radar.core.collect.vault_sources import write_sources_note
from radar.core.collect.vault_sync import REMOVAL_GRACE_SCANS, sync_vault_sources
from radar.core.config import LOG_LEVELS, Settings
from radar.core.constants import BACKUP_LAST_KEY
from radar.core.db import Database
from radar.core.doctor import format_checks, has_failures, run_doctor, run_health
from radar.core.errors import (
    BackupError,
    ConfigError,
    ConflictError,
    DatabaseError,
    JobError,
    MigrationError,
    VaultError,
)
from radar.core.logging import configure_logging
from radar.core.maintenance import backup_database
from radar.core.migrations import applied_versions, apply_pending, discover_migrations
from radar.core.modules import LoadedModules, ModuleLoader
from radar.core.repositories.jobs import JOB_STATUSES, JobRow, JobsRepo, JobStatus
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.schedules import ScheduleRow, SchedulesRepo
from radar.core.repositories.sources import SourceRow, SourcesRepo
from radar.core.runtime import build_registry, ensure_schema_ready
from radar.core.runtime import serve as run_serve
from radar.core.timeutil import format_utc, now_utc
from radar.core.vault.formatter import VaultFormatter


@dataclass(slots=True)
class CliState:
    env_file: Path | None = None
    log_level: str | None = None


def _state(ctx: typer.Context) -> CliState:
    obj = ctx.obj
    return obj if isinstance(obj, CliState) else CliState()


def _build_settings(env_file: Path | None) -> Settings:
    path = env_file if env_file is not None else Path(".env")
    if path.is_file():
        # Make secrets and adapter token variables from .env visible to adapters via os.environ.
        load_dotenv(path, override=False)
    if env_file:
        # pydantic-settings accepts _env_file at runtime; its generated __init__ stub omits it.
        return Settings(_env_file=env_file)  # type: ignore[call-arg]
    return Settings()


def _load_settings(ctx: typer.Context) -> Settings:
    state = _state(ctx)
    try:
        settings = _build_settings(state.env_file)
    except ValidationError as exc:
        typer.echo(f"Configuration error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if state.log_level is not None:
        level = state.log_level.upper()
        if level not in LOG_LEVELS:
            allowed = ", ".join(LOG_LEVELS)
            typer.echo(f"Invalid --log-level {level!r}; expected one of: {allowed}", err=True)
            raise typer.Exit(code=1)
        settings = settings.model_copy(update={"log_level": level})
    return settings


def _ready_db(settings: Settings, modules: LoadedModules | None = None) -> Database:
    db = Database(settings.resolved_db_path)
    try:
        ensure_schema_ready(settings, db, modules)
    except ConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    return db


def _scope_status(
    db: Database,
    migrations_dir: Path,
    scope: str,
    *,
    exists: bool,
) -> dict[str, object]:
    migrations = discover_migrations(migrations_dir, scope)
    known = [migration.version for migration in migrations]
    if not exists:
        return {
            "applied": [],
            "pending": known,
            "unknown": [],
            "current": False,
        }
    applied = applied_versions(db, scope)
    applied_list = [
        {"version": version, "applied_at": applied_at}
        for version, applied_at in sorted(applied.items())
    ]
    pending = sorted(set(known) - set(applied))
    unknown = sorted(set(applied) - set(known))
    return {
        "applied": applied_list,
        "pending": pending,
        "unknown": unknown,
        "current": not pending and not unknown,
    }


def _db_status_payload(settings: Settings, modules: LoadedModules) -> dict[str, object]:
    db = Database(settings.resolved_db_path)
    exists = db.path.is_file()
    core_status = _scope_status(db, settings.migrations_dir / "core", "core", exists=exists)
    module_status: dict[str, object] = {}
    for name, migrations_dir in modules.migrations():
        module_status[name] = _scope_status(
            db,
            migrations_dir,
            f"module:{name}",
            exists=exists,
        )
    return {
        "database": str(db.path),
        "exists": exists,
        "applied": core_status["applied"],
        "pending": core_status["pending"],
        "unknown": core_status["unknown"],
        "current": core_status["current"],
        "modules": module_status,
    }


def _job_line(job: JobRow) -> str:
    progress = "-"
    if job.progress is not None:
        percent = job.progress.get("percent")
        message = job.progress.get("message")
        progress = f"{percent if percent is not None else '-'}%"
        if message:
            progress += f" {message}"
    return (
        f"{job.id}\t{job.status}\t{job.type}\t{job.attempts}/{job.max_attempts}\t"
        f"{format_utc(job.run_after)}\t{progress}"
    )


def _schedule_line(schedule: ScheduleRow) -> str:
    timing = (
        f"every {schedule.interval_seconds}s"
        if schedule.kind == "interval"
        else f"cron {schedule.cron_expr} ({schedule.timezone})"
    )
    return (
        f"{schedule.id}\t{'enabled' if schedule.enabled else 'disabled'}\t"
        f"{schedule.job_type}\t{timing}\tnext={format_utc(schedule.next_run_at)}"
    )


def _source_line(source: SourceRow) -> str:
    last_success = format_utc(source.last_success_at) if source.last_success_at is not None else "-"
    state = "enabled" if source.enabled else "disabled"
    return (
        f"{source.id}\t{source.status}\t{state}\t{source.adapter}\t"
        f"{source.endpoint}\tlast_success={last_success}"
    )


def register_core_commands(app: typer.Typer, *, module_loader: ModuleLoader) -> None:
    """Attach core commands and command groups to the root Typer app."""

    def _modules_for(settings: Settings) -> LoadedModules:
        try:
            return module_loader(settings)
        except ConfigError as exc:
            typer.echo(f"Modules configuration error: {exc}", err=True)
            raise typer.Exit(code=1) from exc

    @app.callback()
    def core_callback(
        ctx: typer.Context,
        env_file: Annotated[
            Path | None,
            typer.Option("--env-file", help="Path to an .env file (default: .env if present)."),
        ] = None,
        log_level: Annotated[
            str | None,
            typer.Option("--log-level", help="Override RADAR_LOG_LEVEL."),
        ] = None,
    ) -> None:
        ctx.obj = CliState(env_file=env_file, log_level=log_level)

    config_app = typer.Typer(help="Effective configuration.", no_args_is_help=True)
    db_app = typer.Typer(help="Database migrations and schema status.", no_args_is_help=True)
    jobs_app = typer.Typer(help="Job queue inspection and control.", no_args_is_help=True)
    schedule_app = typer.Typer(help="Schedules inspection and control.", no_args_is_help=True)
    sources_app = typer.Typer(
        help="Source registry: sync, list, test, enable.", no_args_is_help=True
    )
    formatter_app = typer.Typer(
        help="Vault formatter diagnostics (write-once note + machine file).",
        no_args_is_help=True,
    )
    app.add_typer(config_app, name="config")
    app.add_typer(db_app, name="db")
    app.add_typer(jobs_app, name="jobs")
    app.add_typer(schedule_app, name="schedule")
    app.add_typer(sources_app, name="sources")
    app.add_typer(formatter_app, name="formatter")

    # ---------- config ----------

    @config_app.command("show")
    def config_show(ctx: typer.Context) -> None:
        """Print effective settings as JSON (no secrets are part of Settings)."""
        settings = _load_settings(ctx)
        payload = settings.model_dump(mode="json")
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))

    # ---------- db ----------

    @db_app.command("upgrade")
    def db_upgrade(ctx: typer.Context) -> None:
        """Apply pending SQL migrations."""
        settings = _load_settings(ctx)
        modules = _modules_for(settings)
        try:
            settings.ensure_data_dirs()
            db = Database(settings.resolved_db_path)
            applied = apply_pending(db, settings.migrations_dir / "core", scope="core")
            for name, migrations_dir in modules.migrations():
                applied.extend(apply_pending(db, migrations_dir, scope=f"module:{name}"))
        except (OSError, DatabaseError, MigrationError) as exc:
            typer.echo(f"Migration failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        if applied:
            names = ", ".join(f"{m.scope}:{m.version} ({m.name})" for m in applied)
            typer.echo(f"Applied {len(applied)} migration(s): {names}")
        else:
            typer.echo("Database schema is up to date.")

    @db_app.command("status")
    def db_status(
        ctx: typer.Context,
        json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
    ) -> None:
        """Show applied and pending migrations."""
        settings = _load_settings(ctx)
        modules = _modules_for(settings)
        try:
            payload = _db_status_payload(settings, modules)
        except (DatabaseError, MigrationError) as exc:
            typer.echo(f"Cannot read database status: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        if json_output:
            typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
            return

        applied = payload["applied"]
        applied_count = len(applied) if isinstance(applied, list) else 0
        typer.echo(f"database: {payload['database']} (exists={payload['exists']})")
        typer.echo(f"applied: {applied_count}")
        typer.echo(f"pending: {payload['pending']}")
        if "unknown" in payload and payload["unknown"]:
            typer.echo(f"unknown applied: {payload['unknown']}")
        typer.echo(f"current: {payload['current']}")
        modules_payload = payload.get("modules")
        if isinstance(modules_payload, dict):
            for name, info in modules_payload.items():
                if not isinstance(info, dict):
                    continue
                mod_applied = info.get("applied")
                mod_count = len(mod_applied) if isinstance(mod_applied, list) else 0
                typer.echo(
                    f"module {name}: applied={mod_count} "
                    f"pending={info.get('pending')} current={info.get('current')}"
                )

    # ---------- doctor / health / serve ----------

    @app.command("doctor")
    def doctor(
        ctx: typer.Context,
        json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
    ) -> None:
        """Run full diagnostics: database, WAL, schema, jobs, heartbeat, vault, disk."""
        settings = _load_settings(ctx)
        modules = _modules_for(settings)
        checks = run_doctor(
            settings,
            Database(settings.resolved_db_path),
            modules=modules,
        )
        if json_output:
            typer.echo(
                json.dumps(
                    [check.as_dict() for check in checks],
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            typer.echo(format_checks(checks))
        if has_failures(checks):
            raise typer.Exit(code=1)

    @app.command("health")
    def health(ctx: typer.Context) -> None:
        """Fast health check for container healthcheck."""
        settings = _load_settings(ctx)
        modules = _modules_for(settings)
        checks = run_health(
            settings,
            Database(settings.resolved_db_path),
            modules=modules,
        )
        typer.echo(format_checks(checks))
        if has_failures(checks):
            raise typer.Exit(code=1)

    @app.command("serve")
    def serve_command(ctx: typer.Context) -> None:
        """Run scheduler and worker pool until SIGINT/SIGTERM."""
        settings = _load_settings(ctx)
        modules = _modules_for(settings)
        configure_logging(settings.log_level)
        try:
            run_serve(settings, modules=modules)
        except (ConfigError, DatabaseError, MigrationError, OSError) as exc:
            typer.echo(f"Cannot start serve: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        except KeyboardInterrupt:
            return

    @app.command("backup")
    def backup_command(ctx: typer.Context) -> None:
        """Create and verify a local VACUUM INTO backup, rotating old copies."""
        settings = _load_settings(ctx)
        db = _ready_db(settings)
        settings.ensure_data_dirs()
        now = now_utc()
        try:
            result = backup_database(settings, db, now=now)
            KvRepo(db).set_json(
                BACKUP_LAST_KEY,
                {
                    "path": str(result.path),
                    "at": format_utc(now),
                    "size_bytes": result.size_bytes,
                    "removed": [path.name for path in result.removed],
                },
                now=now,
            )
        except (BackupError, DatabaseError, OSError) as exc:
            typer.echo(f"Backup failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(
            f"Backup created: {result.path} "
            f"({result.size_bytes} bytes, removed={len(result.removed)})"
        )

    # ---------- jobs ----------

    @jobs_app.command("list")
    def jobs_list(
        ctx: typer.Context,
        status: Annotated[str | None, typer.Option("--status", help="Filter by status.")] = None,
        type_filter: Annotated[
            str | None, typer.Option("--type", help="Filter by job type.")
        ] = None,
        limit: Annotated[int, typer.Option("--limit", help="Max rows (1..1000).")] = 20,
        json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
    ) -> None:
        """List jobs, newest first."""
        settings = _load_settings(ctx)
        if status is not None and status not in JOB_STATUSES:
            allowed = ", ".join(JOB_STATUSES)
            typer.echo(f"Invalid status {status!r}; expected one of: {allowed}", err=True)
            raise typer.Exit(code=1)
        if not 1 <= limit <= 1000:
            typer.echo("--limit must be between 1 and 1000", err=True)
            raise typer.Exit(code=1)
        repo = JobsRepo(_ready_db(settings))
        jobs = repo.list(status=status, type_name=type_filter, limit=limit)
        if json_output:
            typer.echo(json.dumps([job.as_dict() for job in jobs], ensure_ascii=False, indent=2))
            return
        if not jobs:
            typer.echo("No jobs.")
            return
        for job in jobs:
            typer.echo(_job_line(job))

    @jobs_app.command("show")
    def jobs_show(
        ctx: typer.Context,
        job_id: Annotated[int, typer.Argument(help="Job id.")],
        json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
    ) -> None:
        """Show one job with payload, progress and errors."""
        settings = _load_settings(ctx)
        job = JobsRepo(_ready_db(settings)).get(job_id)
        if job is None:
            typer.echo(f"Job not found: {job_id}", err=True)
            raise typer.Exit(code=1)
        payload = job.as_dict()
        if json_output:
            typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        for key, value in payload.items():
            rendered = (
                json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
            )
            typer.echo(f"{key}: {rendered}")

    @jobs_app.command("enqueue")
    def jobs_enqueue(
        ctx: typer.Context,
        type_name: Annotated[str, typer.Argument(help="Registered job type, e.g. core.noop.")],
        payload: Annotated[str, typer.Option("--payload", help="JSON object payload.")] = "{}",
        priority: Annotated[
            int | None, typer.Option("--priority", help="Override handler priority.")
        ] = None,
    ) -> None:
        """Enqueue a job immediately using registered handler metadata."""
        settings = _load_settings(ctx)
        modules = _modules_for(settings)
        db = _ready_db(settings, modules)
        try:
            registry = build_registry(modules)
        except (ConfigError, ValueError) as exc:
            typer.echo(f"Cannot build handler registry: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        spec = registry.get(type_name)
        if spec is None:
            known = ", ".join(sorted(item.type for item in registry.all())) or "none"
            typer.echo(f"Unknown job type {type_name!r}; registered: {known}", err=True)
            raise typer.Exit(code=1)

        try:
            parsed: object = json.loads(payload)
        except json.JSONDecodeError as exc:
            typer.echo(f"Invalid --payload JSON: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        if not isinstance(parsed, dict):
            typer.echo("--payload must be a JSON object", err=True)
            raise typer.Exit(code=1)
        payload_dict = cast(dict[str, Any], parsed)
        try:
            validated = spec.payload_model.model_validate(payload_dict)
        except ValidationError as exc:
            typer.echo(f"Payload validation failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        normalized: dict[str, Any] = validated.model_dump(mode="json")

        now = now_utc()
        job_id = JobsRepo(db).enqueue(
            type=type_name,
            payload=normalized,
            priority=priority if priority is not None else spec.priority,
            run_after=now,
            max_attempts=spec.max_attempts,
            now=now,
        )
        if job_id is None:
            typer.echo("Job was not enqueued", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"Enqueued job {job_id} ({type_name}).")

    @jobs_app.command("cancel")
    def jobs_cancel(
        ctx: typer.Context,
        job_id: Annotated[int, typer.Argument(help="Job id.")],
        reason: Annotated[str, typer.Option("--reason", help="Cancellation reason.")] = (
            "cancelled by user"
        ),
    ) -> None:
        """Cancel a queued job or request cooperative cancellation of a running job."""
        settings = _load_settings(ctx)
        updated = JobsRepo(_ready_db(settings)).cancel(job_id, reason=reason, now=now_utc())
        if updated is None:
            typer.echo(f"Job not found: {job_id}", err=True)
            raise typer.Exit(code=1)
        if updated.status == "cancelled":
            typer.echo(f"Job {job_id} cancelled.")
        elif updated.status == "running" and updated.cancel_requested_at is not None:
            typer.echo(f"Cancellation requested for job {job_id}.")
        else:
            typer.echo(f"Job {job_id} is already {updated.status}.")

    @jobs_app.command("retry")
    def jobs_retry(
        ctx: typer.Context,
        job_id: Annotated[int, typer.Argument(help="Job id.")],
    ) -> None:
        """Requeue a dead or cancelled job with a fresh attempt counter."""
        settings = _load_settings(ctx)
        ok = JobsRepo(_ready_db(settings)).manual_retry(job_id, now=now_utc())
        if not ok:
            typer.echo(f"Job {job_id} not found or not in dead/cancelled status", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"Job {job_id} requeued.")

    @jobs_app.command("purge")
    def jobs_purge(
        ctx: typer.Context,
        status: Annotated[
            str,
            typer.Option("--status", help="Terminal status to purge: done, dead or cancelled."),
        ] = "done",
        older_than_days: Annotated[
            int | None,
            typer.Option("--older-than-days", help="Age threshold (default: job_retention_days)."),
        ] = None,
    ) -> None:
        """Delete finished journal jobs in a terminal status older than the threshold."""
        settings = _load_settings(ctx)
        if status not in ("done", "dead", "cancelled"):
            typer.echo("--status must be one of: done, dead, cancelled", err=True)
            raise typer.Exit(code=1)
        days = settings.job_retention_days if older_than_days is None else older_than_days
        if days < 0:
            typer.echo("--older-than-days must be non-negative", err=True)
            raise typer.Exit(code=1)
        now = now_utc()
        cutoff = now - timedelta(days=days)
        deleted = JobsRepo(_ready_db(settings)).purge_finished(
            statuses=(cast(JobStatus, status),),
            before=cutoff,
        )
        typer.echo(f"Purged {deleted} {status} job(s) older than {days} day(s).")

    # ---------- schedule ----------

    @schedule_app.command("list")
    def schedule_list(
        ctx: typer.Context,
        json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
    ) -> None:
        """List schedules."""
        settings = _load_settings(ctx)
        schedules = SchedulesRepo(_ready_db(settings)).list()
        if json_output:
            typer.echo(
                json.dumps(
                    [schedule.as_dict() for schedule in schedules], ensure_ascii=False, indent=2
                )
            )
            return
        if not schedules:
            typer.echo("No schedules.")
            return
        for schedule in schedules:
            typer.echo(_schedule_line(schedule))

    @schedule_app.command("run-now")
    def schedule_run_now(
        ctx: typer.Context,
        schedule_id: Annotated[str, typer.Argument(help="Schedule id.")],
    ) -> None:
        """Enqueue a scheduled job immediately without changing its next_run_at."""
        settings = _load_settings(ctx)
        modules = _modules_for(settings)
        db = _ready_db(settings, modules)
        schedule = SchedulesRepo(db).get(schedule_id)
        if schedule is None:
            typer.echo(f"Schedule not found: {schedule_id}", err=True)
            raise typer.Exit(code=1)
        try:
            registry = build_registry(modules)
        except (ConfigError, ValueError) as exc:
            typer.echo(f"Cannot build handler registry: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        spec = registry.get(schedule.job_type)
        if spec is None:
            typer.echo(
                f"Schedule {schedule_id!r} references unregistered job type {schedule.job_type!r}",
                err=True,
            )
            raise typer.Exit(code=1)
        now = now_utc()
        job_id = JobsRepo(db).enqueue(
            type=schedule.job_type,
            payload=schedule.payload(),
            priority=spec.priority,
            run_after=now,
            max_attempts=spec.max_attempts,
            idempotency_key=f"sched:{schedule.id}:manual:{format_utc(now)}",
            now=now,
        )
        if job_id is None:
            typer.echo("Job was not enqueued", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"Enqueued job {job_id} ({schedule.job_type}) from schedule {schedule_id}.")

    def _set_schedule_enabled(ctx: typer.Context, schedule_id: str, enabled: bool) -> None:
        settings = _load_settings(ctx)
        changed = SchedulesRepo(_ready_db(settings)).set_enabled(
            schedule_id, enabled, now=now_utc()
        )
        if not changed:
            typer.echo(f"Schedule not found: {schedule_id}", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"Schedule {schedule_id} {'enabled' if enabled else 'disabled'}.")

    @schedule_app.command("enable")
    def schedule_enable(
        ctx: typer.Context,
        schedule_id: Annotated[str, typer.Argument(help="Schedule id.")],
    ) -> None:
        """Enable a schedule."""
        _set_schedule_enabled(ctx, schedule_id, True)

    @schedule_app.command("disable")
    def schedule_disable(
        ctx: typer.Context,
        schedule_id: Annotated[str, typer.Argument(help="Schedule id.")],
    ) -> None:
        """Disable a schedule."""
        _set_schedule_enabled(ctx, schedule_id, False)

    # ---------- sources ----------

    @sources_app.command("sync")
    def sources_sync(ctx: typer.Context) -> None:
        """Read Radar/_sources.md and apply it atomically (also runs every minute)."""
        settings = _load_settings(ctx)
        db = _ready_db(settings)
        try:
            outcome = sync_vault_sources(settings, db, now=now_utc())
        except (ConfigError, OSError, DatabaseError) as exc:
            typer.echo(f"Sources sync failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        if outcome.error is not None or outcome.report is None:
            typer.echo(f"Sources sync failed: {outcome.error}", err=True)
            raise typer.Exit(code=1)
        report = outcome.report
        typer.echo(
            "Sources sync: "
            f"created={report.created} updated={report.updated} "
            f"disabled={report.disabled} unchanged={report.unchanged}"
        )
        if outcome.pending_removals:
            pending = ", ".join(
                f"{item.id} ({item.count}/{REMOVAL_GRACE_SCANS})"
                for item in outcome.pending_removals
            )
            typer.echo(f"Pending removals (disabled after next valid sync): {pending}")

    @sources_app.command("export-vault")
    def sources_export_vault(
        ctx: typer.Context,
        force: Annotated[
            bool,
            typer.Option("--force", help="Overwrite an existing sources note."),
        ] = False,
    ) -> None:
        """Create Radar/_sources.md from the legacy config/sources.yaml."""
        settings = _load_settings(ctx)
        try:
            parsed = load_sources_file(settings.sources_file)
            path = settings.resolved_sources_note
            write_sources_note(path, parsed, overwrite=force)
        except (ConfigError, OSError) as exc:
            typer.echo(f"Cannot export sources note: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(f"Exported {len(parsed.sources)} source(s) to {path}")

    @sources_app.command("list")
    def sources_list(
        ctx: typer.Context,
        json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
    ) -> None:
        """List configured sources and their runtime status."""
        settings = _load_settings(ctx)
        sources = SourcesRepo(_ready_db(settings)).list()
        if json_output:
            typer.echo(
                json.dumps([source.as_dict() for source in sources], ensure_ascii=False, indent=2)
            )
            return
        if not sources:
            typer.echo("No sources.")
            return
        for source in sources:
            typer.echo(_source_line(source))

    @sources_app.command("enable")
    def sources_enable(
        ctx: typer.Context,
        source_id: Annotated[str, typer.Argument(help="Source id.")],
    ) -> None:
        """Reset source failures/dead state and re-enable its poll schedule."""
        settings = _load_settings(ctx)
        db = _ready_db(settings)
        try:
            row = enable_source(db, source_id, now=now_utc())
        except (ConfigError, DatabaseError) as exc:
            typer.echo(f"Cannot enable source: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        if row is None:
            typer.echo(f"Source not found: {source_id}", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"Source {source_id} enabled (status=ok).")

    @sources_app.command("test")
    def sources_test(
        ctx: typer.Context,
        source_id: Annotated[str, typer.Argument(help="Source id.")],
    ) -> None:
        """Dry-run fetch and parse a source; does not write raw_items or change state."""
        settings = _load_settings(ctx)
        db = _ready_db(settings)

        async def _run() -> SourceTestResult:
            http = AsyncHttpClient(settings)
            try:
                return await dry_run_source(db=db, source_id=source_id, http=http)
            finally:
                await http.aclose()

        try:
            result = asyncio.run(_run())
        except (ConfigError, JobError, DatabaseError, OSError) as exc:
            typer.echo(f"Source test failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        if result.not_modified:
            typer.echo(f"Source {source_id}: not modified (HTTP 304).")
            return
        typer.echo(f"Source {source_id}: fetched {result.entries_count} entries.")
        for title, url in result.sample:
            typer.echo(f"- {title or '(no title)'} — {url or '(no url)'}")

    # ---------- formatter ----------

    @formatter_app.command("test")
    def formatter_test(ctx: typer.Context) -> None:
        """Write a test note (write-once) and update a machine file in the vault."""
        settings = _load_settings(ctx)
        db = _ready_db(settings)
        vault = VaultFormatter(settings, db)
        now = now_utc()
        note_path = "formatter-test.md"
        machine_path = "_machine/formatter-test.md"

        try:
            try:
                note = vault.create_note(
                    owner="core",
                    path=note_path,
                    template="core:formatter_test.md.j2",
                    context={"title": "Radar formatter test", "now": now},
                    frontmatter={
                        "type": "formatter-test",
                        "generator": "radar",
                        "owner": "core",
                        "generated_at": format_utc(now),
                    },
                )
                typer.echo(f"Created note: {note.path} ({note.content_hash[:12]})")
            except ConflictError:
                typer.echo(f"Test note already exists (write-once): {note_path}")

            machine = vault.write_machine_file(
                owner="core",
                path=machine_path,
                template="core:formatter_machine.md.j2",
                context={"now": now},
                frontmatter={
                    "type": "formatter-test",
                    "generator": "radar",
                    "owner": "core",
                    "generated_at": format_utc(now),
                },
            )
        except (VaultError, DatabaseError, OSError) as exc:
            typer.echo(f"Formatter test failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        typer.echo(f"Updated machine file: {machine.path} ({machine.content_hash[:12]})")
