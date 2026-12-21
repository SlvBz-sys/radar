"""Runtime wiring for ``radar serve``: schema check, scheduler and worker pool."""

from __future__ import annotations

import asyncio
import signal

from radar.core.builtin import build_builtin_handlers
from radar.core.clock import SystemClock
from radar.core.collect.fetch import build_fetch_source_handler
from radar.core.collect.http import AsyncHttpClient
from radar.core.collect.registry import build_default_adapters
from radar.core.config import Settings
from radar.core.db import Database
from radar.core.doctor import check_database, check_module_schemas, check_schema
from radar.core.errors import ConfigError
from radar.core.jobs.registry import HandlerRegistry
from radar.core.jobs.worker import WorkerPool
from radar.core.maintenance import build_core_schedules, build_maintenance_handlers
from radar.core.modules import LoadedModules
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.scheduler.loop import SchedulerLoop
from radar.core.scheduler.seeding import seed_schedules
from radar.core.vault.formatter import VaultFormatter


def build_registry(modules: LoadedModules | None = None) -> HandlerRegistry:
    """Create the registry with built-in core handlers plus enabled module handlers."""
    loaded = modules if modules is not None else LoadedModules()
    registry = HandlerRegistry()
    for spec in build_builtin_handlers():
        registry.register(spec)
    registry.register(build_fetch_source_handler(build_default_adapters()))
    for spec in build_maintenance_handlers():
        registry.register(spec)
    for spec in loaded.handlers():
        try:
            registry.register(spec)
        except ValueError as exc:
            raise ConfigError(f"Cannot register module handler: {exc}") from exc
    return registry


def ensure_schema_ready(
    settings: Settings,
    db: Database,
    modules: LoadedModules | None = None,
) -> None:
    """Raise ConfigError unless the database and all enabled module schemas are current."""
    loaded = modules if modules is not None else LoadedModules()
    db_check = check_database(db)
    if db_check.status == "error":
        raise ConfigError(db_check.detail)
    schema_check = check_schema(db, settings.migrations_dir / "core")
    if schema_check.status == "error":
        raise ConfigError(schema_check.detail)
    for module_check in check_module_schemas(db, loaded):
        if module_check.status == "error":
            raise ConfigError(f"{module_check.name}: {module_check.detail}")


async def serve_async(
    settings: Settings,
    stop_event: asyncio.Event | None = None,
    modules: LoadedModules | None = None,
) -> None:
    """Run scheduler and worker concurrently until stop_event is set.

    If either service fails, the other is asked to stop gracefully and the first error is
    re-raised after cleanup.
    """
    loaded = modules if modules is not None else LoadedModules()
    settings.ensure_data_dirs()
    db = Database(settings.resolved_db_path)
    ensure_schema_ready(settings, db, loaded)

    clock = SystemClock(settings.timezone)
    registry = build_registry(loaded)
    stop = stop_event if stop_event is not None else asyncio.Event()
    http = AsyncHttpClient(settings)
    vault = VaultFormatter(settings, db, extra_template_dirs=loaded.template_dirs())

    seed_schedules(
        db,
        [
            ("core", spec)
            for spec in build_core_schedules(
                settings.timezone,
                sources_sync_seconds=settings.sources_sync_seconds,
            )
        ]
        + list(loaded.schedules()),
        clock.now(),
    )
    cleanup_at = clock.now()
    JobsRepo(db).cancel_unknown_types(
        [spec.type for spec in registry.all()],
        now=cleanup_at,
    )
    SchedulesRepo(db).disable_orphan_modules(loaded.names(), now=cleanup_at)

    scheduler = SchedulerLoop(
        db=db,
        clock=clock,
        registry=registry,
        tick_seconds=settings.scheduler_tick_seconds,
    )
    worker = WorkerPool(
        config=settings,
        db=db,
        clock=clock,
        registry=registry,
        http=http,
        vault=vault,
    )

    scheduler_task = asyncio.create_task(scheduler.run(stop), name="radar-scheduler")
    worker_task = asyncio.create_task(worker.run(stop), name="radar-worker")
    stop_task = asyncio.create_task(stop.wait(), name="radar-stop")
    first_error: BaseException | None = None

    try:
        done, _pending = await asyncio.wait(
            {scheduler_task, worker_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            if task is stop_task or task.cancelled():
                continue
            exc = task.exception()
            if exc is not None and first_error is None:
                first_error = exc

        stop.set()
        results = await asyncio.gather(
            scheduler_task,
            worker_task,
            return_exceptions=True,
        )
        for result in results:
            if (
                isinstance(result, BaseException)
                and not isinstance(result, asyncio.CancelledError)
                and first_error is None
            ):
                first_error = result
        if first_error is not None:
            raise first_error
    finally:
        stop.set()
        for task in (stop_task, scheduler_task, worker_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(stop_task, scheduler_task, worker_task, return_exceptions=True)
        await http.aclose()


def serve(settings: Settings, *, modules: LoadedModules | None = None) -> None:
    """Blocking entry point for ``radar serve`` with SIGINT/SIGTERM handling."""

    async def _main() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        installed: list[signal.Signals] = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
                installed.append(sig)
            except NotImplementedError, RuntimeError:
                pass
        try:
            await serve_async(settings, stop_event=stop, modules=modules)
        finally:
            for sig in installed:
                loop.remove_signal_handler(sig)

    asyncio.run(_main())
