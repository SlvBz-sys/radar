"""Radar samari module: daily Linux lessons, labs, weekly reviews and reactions."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from radar.core.contracts import HandlerSpec, JobContext, Module, ScheduleSpec

from .config import load_samari_config
from .handler import (
    SamariLabPayload,
    SamariLessonPayload,
    SamariReviewPayload,
    SamariScanPayload,
    handle_samari_lab,
    handle_samari_lesson,
    handle_samari_review,
    handle_samari_scan,
)
from .knowledge import KnowledgeMap, load_knowledge

PACKAGE_DIR = Path(__file__).resolve().parent


def build(config: Mapping[str, Any]) -> Module:
    """Build the samari module from ``config.samari`` (config/modules.yaml)."""
    samari_config = load_samari_config(config)
    knowledge: KnowledgeMap = load_knowledge()

    async def run_lesson(ctx: JobContext, payload: Any) -> None:
        await handle_samari_lesson(ctx, payload, config=samari_config, knowledge=knowledge)

    async def run_lab(ctx: JobContext, payload: Any) -> None:
        await handle_samari_lab(ctx, payload, config=samari_config, knowledge=knowledge)

    async def run_review(ctx: JobContext, payload: Any) -> None:
        await handle_samari_review(ctx, payload, config=samari_config, knowledge=knowledge)

    async def run_scan(ctx: JobContext, payload: Any) -> None:
        await handle_samari_scan(ctx, payload, config=samari_config, knowledge=knowledge)

    handlers = (
        HandlerSpec(
            type="samari.lesson",
            payload_model=SamariLessonPayload,
            run=run_lesson,
            concurrency_group="llm",
            priority=20,
            timeout_seconds=300,
            max_attempts=2,
            backoff_base_seconds=60.0,
            backoff_max_seconds=3600.0,
        ),
        HandlerSpec(
            type="samari.lab",
            payload_model=SamariLabPayload,
            run=run_lab,
            concurrency_group="llm",
            priority=20,
            timeout_seconds=300,
            max_attempts=2,
            backoff_base_seconds=60.0,
            backoff_max_seconds=3600.0,
        ),
        HandlerSpec(
            type="samari.review",
            payload_model=SamariReviewPayload,
            run=run_review,
            concurrency_group="default",
            priority=10,
            timeout_seconds=120,
            max_attempts=2,
            backoff_base_seconds=30.0,
            backoff_max_seconds=300.0,
        ),
        HandlerSpec(
            type="samari.scan",
            payload_model=SamariScanPayload,
            run=run_scan,
            concurrency_group="default",
            priority=5,
            timeout_seconds=120,
            max_attempts=2,
            backoff_base_seconds=30.0,
            backoff_max_seconds=300.0,
        ),
    )
    schedules = (
        ScheduleSpec(
            id="samari.lesson",
            job_type="samari.lesson",
            kind="cron",
            cron=samari_config.lesson_cron,
            timezone=samari_config.timezone,
            misfire_policy="coalesce",
            grace_seconds=3600,
            payload={},
        ),
        ScheduleSpec(
            id="samari.lab",
            job_type="samari.lab",
            kind="cron",
            cron=samari_config.lab_cron,
            timezone=samari_config.timezone,
            misfire_policy="coalesce",
            grace_seconds=3600,
            payload={},
        ),
        ScheduleSpec(
            id="samari.review",
            job_type="samari.review",
            kind="cron",
            cron=samari_config.review_cron,
            timezone=samari_config.timezone,
            misfire_policy="coalesce",
            grace_seconds=3600,
            payload={},
        ),
        ScheduleSpec(
            id="samari.scan",
            job_type="samari.scan",
            kind="interval",
            interval_seconds=samari_config.scan_interval_seconds,
            timezone=samari_config.timezone,
            misfire_policy="coalesce",
            grace_seconds=300,
            payload={},
        ),
    )
    return Module(
        name="samari",
        migrations_dir=PACKAGE_DIR / "migrations",
        handlers=handlers,
        schedules=schedules,
        templates_dir=PACKAGE_DIR / "templates",
    )


__all__ = ["build"]
