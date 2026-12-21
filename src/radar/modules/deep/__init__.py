"""Radar deep module: #deep/!deep watcher and AI research briefs."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from radar.core.contracts import HandlerSpec, JobContext, Module, ScheduleSpec

from .config import load_deep_config
from .research import DeepResearchPayload, handle_deep_research
from .watcher import DeepWatchPayload, handle_deep_watch

PACKAGE_DIR = Path(__file__).resolve().parent


def build(config: Mapping[str, Any]) -> Module:
    """Build the deep module from ``config.deep`` (config/modules.yaml)."""
    deep_config = load_deep_config(config)

    async def run_watch(ctx: JobContext, payload: Any) -> None:
        await handle_deep_watch(ctx, payload, config=deep_config)

    async def run_research(ctx: JobContext, payload: Any) -> None:
        await handle_deep_research(ctx, payload, config=deep_config)

    watch_handler = HandlerSpec(
        type="deep.watch",
        payload_model=DeepWatchPayload,
        run=run_watch,
        concurrency_group="default",
        priority=10,
        timeout_seconds=60,
        max_attempts=2,
        backoff_base_seconds=30.0,
        backoff_max_seconds=300.0,
    )
    research_handler = HandlerSpec(
        type="deep.research",
        payload_model=DeepResearchPayload,
        run=run_research,
        concurrency_group="llm",
        priority=25,
        timeout_seconds=600,
        max_attempts=2,
        backoff_base_seconds=60.0,
        backoff_max_seconds=3600.0,
    )
    schedule = ScheduleSpec(
        id="deep.watch",
        job_type="deep.watch",
        kind="interval",
        interval_seconds=deep_config.interval_seconds,
        timezone=deep_config.timezone,
        misfire_policy="coalesce",
        grace_seconds=60,
        payload={},
    )
    return Module(
        name="deep",
        migrations_dir=PACKAGE_DIR / "migrations",
        handlers=(watch_handler, research_handler),
        schedules=(schedule,),
        templates_dir=PACKAGE_DIR / "templates",
    )


__all__ = ["build"]
