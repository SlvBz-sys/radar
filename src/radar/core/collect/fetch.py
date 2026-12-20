"""core.fetch_source job handler: fetch one source, upsert raw items, update runtime state."""

from __future__ import annotations

from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field

from radar.core.collect.registry import AdapterRegistry
from radar.core.config import ID_PATTERN
from radar.core.contracts import (
    FetchResult,
    FetchState,
    HandlerSpec,
    JobContext,
    SourceRef,
)
from radar.core.errors import (
    JobCancelled,
    PermanentJobError,
    RetryableJobError,
    RetryLaterJobError,
)
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.repositories.sources import SourceRow, SourcesRepo, SourceStatus

FETCH_SOURCE_JOB_TYPE = "core.fetch_source"
SOURCE_DEGRADED_THRESHOLD = 3


def source_poll_schedule_id(source_id: str) -> str:
    return f"source.poll:{source_id}"


class FetchSourcePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(pattern=ID_PATTERN)


async def _fetch_adapter(
    ctx: JobContext,
    source: SourceRow,
    adapters: AdapterRegistry,
) -> FetchResult:
    sources_repo = SourcesRepo(ctx.db)
    try:
        adapter = adapters.get(source.adapter)
        if adapter is None:
            raise PermanentJobError(f"Unknown adapter {source.adapter!r} for source {source.id!r}")
        raw_repo = RawItemsRepo(ctx.db)
        state = FetchState(
            etag=source.etag,
            last_modified=source.last_modified,
            cursor=dict(source.cursor),
            known_external_ids=raw_repo.known_external_ids(source.id),
        )
        ref = SourceRef(id=source.id, endpoint=source.endpoint, options=dict(source.options))
        return await adapter.fetch(ref, state, ctx.http)
    except RetryLaterJobError as exc:
        now = ctx.clock.now()
        sources_repo.record_failure(source.id, error=str(exc), status="degraded", now=now)
        raise
    except RetryableJobError as exc:
        now = ctx.clock.now()
        failures = source.consecutive_failures + 1
        status: SourceStatus = (
            "degraded"
            if failures >= SOURCE_DEGRADED_THRESHOLD or source.status == "degraded"
            else "ok"
        )
        sources_repo.record_failure(source.id, error=str(exc), status=status, now=now)
        raise
    except PermanentJobError as exc:
        now = ctx.clock.now()
        sources_repo.record_failure(source.id, error=str(exc), status="dead", now=now)
        SchedulesRepo(ctx.db).set_enabled(source_poll_schedule_id(source.id), False, now=now)
        raise
    except JobCancelled:
        raise
    except Exception as exc:
        now = ctx.clock.now()
        failures = source.consecutive_failures + 1
        status = (
            "degraded"
            if failures >= SOURCE_DEGRADED_THRESHOLD or source.status == "degraded"
            else "ok"
        )
        message = f"adapter error: {exc!r}"
        sources_repo.record_failure(source.id, error=message, status=status, now=now)
        raise RetryableJobError(message) from exc


async def fetch_source(
    ctx: JobContext,
    source_id: str,
    adapters: AdapterRegistry,
) -> None:
    sources_repo = SourcesRepo(ctx.db)
    source = sources_repo.get(source_id)
    if source is None:
        ctx.log.warning(
            "source %s not found; skipping fetch",
            source_id,
            extra={"event": "source_not_found"},
        )
        return
    if not source.enabled or source.status in ("disabled", "dead"):
        ctx.log.info(
            "source %s is %s; skipping fetch",
            source.id,
            source.status if not source.enabled else "disabled",
            extra={"event": "source_fetch_skipped"},
        )
        return

    ctx.set_progress(percent=10, message=f"fetching {source.id}")
    result = await _fetch_adapter(ctx, source, adapters)

    now = ctx.clock.now()
    if result.not_modified:
        stats_text = "not modified (304)"
        event = "source_not_modified"
    else:
        stats = RawItemsRepo(ctx.db).upsert_entries(source.id, result.entries, now=now)
        stats_text = (
            f"inserted={stats.inserted} updated={stats.updated} unchanged={stats.unchanged}"
        )
        event = "source_fetched"

    sources_repo.record_success(
        source.id,
        etag=result.state.etag,
        last_modified=result.state.last_modified,
        cursor=result.state.cursor,
        now=now,
    )
    ctx.set_progress(percent=100, message=f"fetched {source.id}")
    ctx.log.info(
        "source %s: %s",
        source.id,
        stats_text,
        extra={"event": event},
    )


def build_fetch_source_handler(adapters: AdapterRegistry) -> HandlerSpec:
    async def run(ctx: JobContext, payload: Any) -> None:
        model = cast(FetchSourcePayload, payload)
        await fetch_source(ctx, model.source_id, adapters)

    return HandlerSpec(
        type=FETCH_SOURCE_JOB_TYPE,
        payload_model=FetchSourcePayload,
        run=run,
        concurrency_group="fetch",
        priority=50,
        timeout_seconds=120,
        max_attempts=3,
        backoff_base_seconds=30.0,
        backoff_max_seconds=3600.0,
    )
