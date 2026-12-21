"""Radar brief module: deterministic morning briefing rendered into the Obsidian vault."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from radar.core.contracts import HandlerSpec, JobContext, Module, ScheduleSpec

from .config import load_brief_config
from .handler import BriefPayload, handle_brief_daily

PACKAGE_DIR = Path(__file__).resolve().parent


def build(config: Mapping[str, Any]) -> Module:
    """Build the brief module from ``config.brief`` (config/modules.yaml)."""
    brief_config = load_brief_config(config)

    async def run(ctx: JobContext, payload: Any) -> None:
        await handle_brief_daily(ctx, payload, config=brief_config)

    handler = HandlerSpec(
        type="brief.daily",
        payload_model=BriefPayload,
        run=run,
        concurrency_group="default",
        priority=5,
        timeout_seconds=60,
        max_attempts=2,
        backoff_base_seconds=60.0,
        backoff_max_seconds=3600.0,
    )
    schedule = ScheduleSpec(
        id="brief.daily",
        job_type="brief.daily",
        kind="cron",
        cron=brief_config.cron,
        timezone=brief_config.timezone,
        misfire_policy="coalesce",
        grace_seconds=3600,
        payload={},
    )
    return Module(
        name="brief",
        handlers=(handler,),
        schedules=(schedule,),
        templates_dir=PACKAGE_DIR / "templates",
    )


__all__ = ["build"]
