"""Job handler for ``processing.update`` (incremental extraction + active-layer rebuild)."""

from __future__ import annotations

import asyncio
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from radar.core.contracts import JobContext
from radar.core.timeutil import format_utc

from .config import ProcessingConfig
from .pipeline import extract_batch, rebuild_active_layer
from .repository import ProcessingRepo
from .taxonomy import Taxonomy

STATUS_NOTE_PATH = "_machine/processing.md"


class ProcessingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["incremental", "full"] = "incremental"
    limit: int | None = Field(default=None, ge=1, le=100000)


async def handle_processing_update(
    ctx: JobContext,
    payload: Any,
    *,
    config: ProcessingConfig,
    taxonomy: Taxonomy,
    stopwords: frozenset[str],
) -> None:
    model = cast(ProcessingPayload, payload)
    now = ctx.clock.now()
    repo = ProcessingRepo(ctx.db)

    ctx.set_progress(percent=1, message="preparing processing run")
    if model.mode == "full":
        ctx.log.info(
            "full processing rebuild requested",
            extra={"event": "processing_full_rebuild"},
        )
        await asyncio.to_thread(repo.reset_derived)
    await asyncio.to_thread(repo.upsert_topics, taxonomy, now=now)

    source_tags = await asyncio.to_thread(repo.load_source_tags)
    total_pending = await asyncio.to_thread(repo.count_pending)
    remaining_limit = model.limit
    processed = 0
    ctx.log.info(
        "processing batch started: pending=%d mode=%s",
        total_pending,
        model.mode,
        extra={"event": "processing_started", "pending": total_pending, "mode": model.mode},
    )

    while True:
        ctx.check_cancelled()
        if remaining_limit is not None and remaining_limit <= 0:
            break
        batch_limit = config.batch_size
        if remaining_limit is not None:
            batch_limit = min(batch_limit, remaining_limit)
        batch = await asyncio.to_thread(repo.fetch_pending, limit=batch_limit)
        if not batch:
            break

        documents = await asyncio.to_thread(
            extract_batch,
            batch,
            source_tags,
            taxonomy,
            stopwords,
            config,
            now,
        )
        await asyncio.to_thread(repo.save_extracted_batch, documents)
        processed += len(batch)
        if remaining_limit is not None:
            remaining_limit -= len(batch)
        percent = min(80, 5 + int(75 * processed / total_pending)) if total_pending > 0 else 80
        ctx.set_progress(percent=percent, message=f"processed {processed}/{total_pending}")

    ctx.check_cancelled()
    ctx.set_progress(percent=85, message="rebuilding stories and trends")
    summary = await asyncio.to_thread(
        rebuild_active_layer,
        ctx.db,
        config=config,
        taxonomy=taxonomy,
        stopwords=stopwords,
        now=now,
    )

    if config.status_note:
        ctx.vault.write_machine_file(
            owner="module:processing",
            path=STATUS_NOTE_PATH,
            template="processing:status.md.j2",
            context={
                "generated_at": now,
                "processed_documents": processed,
                "window_hours": config.story_window_hours,
                "summary": summary,
                "dup_threshold": config.duplicate_threshold,
                "story_threshold": config.story_threshold,
            },
            frontmatter={
                "type": "radar-processing",
                "generator": "processing",
                "owner": "module:processing",
                "generated_at": format_utc(now),
            },
        )

    ctx.log.info(
        "processing complete: processed=%d stories=%d active_documents=%d pending=%d",
        processed,
        summary.active_stories,
        summary.active_documents,
        summary.pending_documents,
        extra={
            "event": "processing_completed",
            "documents_processed": processed,
            "active_stories": summary.active_stories,
            "active_documents": summary.active_documents,
            "pending_documents": summary.pending_documents,
        },
    )
    ctx.set_progress(percent=100, message="processing complete")
