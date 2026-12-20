"""Built-in core handlers (M2: core.noop smoke handler)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from radar.core.contracts import HandlerSpec, JobContext


class NoopPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def run_noop(ctx: JobContext, payload: Any) -> None:
    del payload
    ctx.set_progress(percent=50, message="core.noop running")
    ctx.log.info("core.noop executed", extra={"event": "core_noop_ran"})
    ctx.check_cancelled()
    ctx.set_progress(percent=100, message="core.noop done")


def build_builtin_handlers() -> list[HandlerSpec]:
    return [
        HandlerSpec(
            type="core.noop",
            payload_model=NoopPayload,
            run=run_noop,
            concurrency_group="default",
            priority=0,
            timeout_seconds=30,
            max_attempts=3,
            backoff_base_seconds=30.0,
            backoff_max_seconds=3600.0,
        )
    ]
