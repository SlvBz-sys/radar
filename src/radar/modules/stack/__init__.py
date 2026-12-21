"""Radar stack module: personal stack inventory matching, EOL and brief actions."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from radar.core.contracts import HandlerSpec, JobContext, Module, ScheduleSpec

from .catalog import load_catalog
from .config import load_stack_config
from .handler import StackPayload, handle_stack_update

PACKAGE_DIR = Path(__file__).resolve().parent


def build(config: Mapping[str, Any]) -> Module:
    """Build the stack module from ``config.stack`` (config/modules.yaml)."""
    stack_config = load_stack_config(config)
    catalog = load_catalog(PACKAGE_DIR / "catalog.yaml")

    async def run(ctx: JobContext, payload: Any) -> None:
        await handle_stack_update(
            ctx,
            payload,
            config=stack_config,
            catalog=catalog,
        )

    handler = HandlerSpec(
        type="stack.update",
        payload_model=StackPayload,
        run=run,
        concurrency_group="default",
        priority=5,
        timeout_seconds=120,
        max_attempts=2,
        backoff_base_seconds=60.0,
        backoff_max_seconds=3600.0,
    )
    schedule = ScheduleSpec(
        id="stack.update",
        job_type="stack.update",
        kind="interval",
        interval_seconds=stack_config.interval_seconds,
        timezone=stack_config.timezone,
        misfire_policy="coalesce",
        grace_seconds=300,
        payload={},
    )
    return Module(
        name="stack",
        migrations_dir=PACKAGE_DIR / "migrations",
        handlers=(handler,),
        schedules=(schedule,),
        templates_dir=PACKAGE_DIR / "templates",
    )


__all__ = ["build"]
