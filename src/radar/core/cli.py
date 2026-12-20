"""Typer commands for the Radar core (M1: config, db, doctor, health)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from radar.core.config import LOG_LEVELS, Settings
from radar.core.db import Database
from radar.core.doctor import format_checks, has_failures, run_doctor, run_health
from radar.core.errors import DatabaseError, MigrationError
from radar.core.migrations import applied_versions, apply_pending, discover_migrations


@dataclass(slots=True)
class CliState:
    env_file: Path | None = None
    log_level: str | None = None


def _state(ctx: typer.Context) -> CliState:
    obj = ctx.obj
    return obj if isinstance(obj, CliState) else CliState()


def _build_settings(env_file: Path | None) -> Settings:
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


def _db_status_payload(settings: Settings) -> dict[str, object]:
    db = Database(settings.resolved_db_path)
    migrations = discover_migrations(settings.migrations_dir / "core", "core")
    known = [migration.version for migration in migrations]
    if not db.path.is_file():
        return {
            "database": str(db.path),
            "exists": False,
            "applied": [],
            "pending": known,
            "current": False,
        }
    applied = applied_versions(db, "core")
    applied_list = [
        {"version": version, "applied_at": applied_at}
        for version, applied_at in sorted(applied.items())
    ]
    pending = sorted(set(known) - set(applied))
    unknown = sorted(set(applied) - set(known))
    return {
        "database": str(db.path),
        "exists": True,
        "applied": applied_list,
        "pending": pending,
        "unknown": unknown,
        "current": not pending and not unknown,
    }


def register_core_commands(app: typer.Typer) -> None:
    """Attach core commands and command groups to the root Typer app."""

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
    app.add_typer(config_app, name="config")
    app.add_typer(db_app, name="db")

    @config_app.command("show")
    def config_show(ctx: typer.Context) -> None:
        """Print effective settings as JSON (no secrets are part of Settings)."""
        settings = _load_settings(ctx)
        payload = settings.model_dump(mode="json")
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))

    @db_app.command("upgrade")
    def db_upgrade(ctx: typer.Context) -> None:
        """Apply pending SQL migrations."""
        settings = _load_settings(ctx)
        try:
            settings.ensure_data_dirs()
            db = Database(settings.resolved_db_path)
            applied = apply_pending(db, settings.migrations_dir / "core", scope="core")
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
        try:
            payload = _db_status_payload(settings)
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

    @app.command("doctor")
    def doctor(
        ctx: typer.Context,
        json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
    ) -> None:
        """Run full diagnostics: database, WAL, schema, vault, disk."""
        settings = _load_settings(ctx)
        checks = run_doctor(settings, Database(settings.resolved_db_path))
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
        checks = run_health(settings, Database(settings.resolved_db_path))
        typer.echo(format_checks(checks))
        if has_failures(checks):
            raise typer.Exit(code=1)
