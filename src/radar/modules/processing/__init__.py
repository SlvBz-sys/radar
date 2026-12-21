"""Radar processing module: deterministic cleanup, dedupe, stories, topics and trends."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from radar.core.contracts import HandlerSpec, JobContext, Module, ScheduleSpec

from .config import load_processing_config
from .handler import ProcessingPayload, handle_processing_update
from .taxonomy import load_taxonomy
from .text import load_stopwords

PACKAGE_DIR = Path(__file__).resolve().parent


def build(config: Mapping[str, Any]) -> Module:
    """Build the processing module from ``config.processing`` (config/modules.yaml)."""
    processing_config = load_processing_config(config)
    stopwords = load_stopwords(PACKAGE_DIR / "stopwords.yaml")
    taxonomy = load_taxonomy(PACKAGE_DIR / "taxonomy.yaml", stopwords)

    async def run(ctx: JobContext, payload: Any) -> None:
        await handle_processing_update(
            ctx,
            payload,
            config=processing_config,
            taxonomy=taxonomy,
            stopwords=stopwords,
        )

    handler = HandlerSpec(
        type="processing.update",
        payload_model=ProcessingPayload,
        run=run,
        concurrency_group="cpu",
        priority=10,
        timeout_seconds=600,
        max_attempts=2,
        backoff_base_seconds=60.0,
        backoff_max_seconds=3600.0,
    )
    schedule = ScheduleSpec(
        id="processing.update",
        job_type="processing.update",
        kind="interval",
        interval_seconds=processing_config.interval_seconds,
        timezone=processing_config.timezone,
        misfire_policy="coalesce",
        grace_seconds=300,
        payload={},
    )
    return Module(
        name="processing",
        migrations_dir=PACKAGE_DIR / "migrations",
        handlers=(handler,),
        schedules=(schedule,),
        templates_dir=PACKAGE_DIR / "templates",
    )


__all__ = ["build"]
