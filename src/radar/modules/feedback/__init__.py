"""Radar feedback module: read #radar/* reactions from Obsidian brief notes."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from radar.core.contracts import HandlerSpec, JobContext, Module, ScheduleSpec

from .config import load_feedback_config
from .handler import FeedbackPayload, handle_feedback_scan

PACKAGE_DIR = Path(__file__).resolve().parent


def build(config: Mapping[str, Any]) -> Module:
    """Build the feedback module from ``config.feedback`` (config/modules.yaml)."""
    feedback_config = load_feedback_config(config)

    async def run(ctx: JobContext, payload: Any) -> None:
        await handle_feedback_scan(ctx, payload, config=feedback_config)

    handler = HandlerSpec(
        type="feedback.scan",
        payload_model=FeedbackPayload,
        run=run,
        concurrency_group="default",
        priority=5,
        timeout_seconds=60,
        max_attempts=2,
        backoff_base_seconds=60.0,
        backoff_max_seconds=3600.0,
    )
    schedule = ScheduleSpec(
        id="feedback.scan",
        job_type="feedback.scan",
        kind="interval",
        interval_seconds=feedback_config.interval_seconds,
        timezone=feedback_config.timezone,
        misfire_policy="coalesce",
        grace_seconds=300,
        payload={},
    )
    return Module(
        name="feedback",
        migrations_dir=PACKAGE_DIR / "migrations",
        handlers=(handler,),
        schedules=(schedule,),
        templates_dir=PACKAGE_DIR / "templates",
    )


__all__ = ["build"]
