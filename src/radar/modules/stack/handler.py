"""Job handler for ``stack.update``: parse inventory, match alerts, write status note."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict

from radar.core.contracts import JobContext
from radar.core.timeutil import format_utc

from .catalog import Catalog
from .config import StackConfig
from .eol import fetch_eol_alerts
from .matcher import build_stack_alerts
from .repository import StackRepo
from .stack_files import parse_stack_files

STATUS_NOTE_PATH = "_machine/stack.md"


class StackPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def handle_stack_update(
    ctx: JobContext,
    payload: Any,
    *,
    config: StackConfig,
    catalog: Catalog,
) -> None:
    del payload
    now = ctx.clock.now()
    repo = StackRepo(ctx.db)
    ctx.set_progress(percent=5, message="reading stack notes")

    parse_result = await asyncio.to_thread(
        parse_stack_files,
        ctx.config.vault_root,
        config.stack_files,
    )
    if parse_result.errors:
        for error in parse_result.errors:
            ctx.log.warning(
                "stack note error: %s",
                error,
                extra={"event": "stack_note_error"},
            )
    else:
        await asyncio.to_thread(repo.replace_inventory, parse_result.items, now=now)
        ctx.log.info(
            "stack inventory loaded: items=%d files=%d",
            len(parse_result.items),
            parse_result.files_found,
            extra={
                "event": "stack_inventory_loaded",
                "stack_items": len(parse_result.items),
                "stack_files": parse_result.files_found,
            },
        )

    inventory = await asyncio.to_thread(repo.load_inventory)
    ctx.set_progress(percent=35, message="matching stack against recent items")

    eol_result = await fetch_eol_alerts(
        ctx.http,
        inventory,
        catalog,
        config,
        now=now,
    )
    for error in eol_result.errors:
        ctx.log.warning(
            "EOL source error: %s",
            error,
            extra={"event": "stack_eol_error"},
        )

    raw_items = []
    if inventory:
        cutoff = now - timedelta(hours=config.lookback_hours)
        raw_items = await asyncio.to_thread(
            repo.load_recent_raw_items,
            cutoff=cutoff,
        )
    alerts = await asyncio.to_thread(
        build_stack_alerts,
        raw_items,
        inventory,
        catalog=catalog,
        eol_alerts=list(eol_result.alerts),
        config=config,
        now=now,
    )
    await asyncio.to_thread(repo.replace_alerts, alerts, now=now)
    summary = await asyncio.to_thread(repo.load_summary)

    if config.status_note:
        ctx.vault.write_machine_file(
            owner="module:stack",
            path=STATUS_NOTE_PATH,
            template="stack:status.md.j2",
            context={
                "generated_at": now,
                "stack_files": config.stack_files,
                "files_found": parse_result.files_found,
                "parse_errors": parse_result.errors,
                "eol_errors": eol_result.errors,
                "eol_enabled": config.eol_enabled,
                "summary": summary,
            },
            frontmatter={
                "type": "radar-stack",
                "generator": "stack",
                "owner": "module:stack",
                "generated_at": format_utc(now),
            },
        )

    ctx.log.info(
        "stack update complete: items=%d alerts=%d act=%d plan=%d",
        summary.inventory_count,
        len(summary.alerts),
        summary.severity_counts.get("act", 0),
        summary.severity_counts.get("plan", 0),
        extra={
            "event": "stack_updated",
            "stack_items": summary.inventory_count,
            "stack_alerts": len(summary.alerts),
            "stack_act": summary.severity_counts.get("act", 0),
            "stack_plan": summary.severity_counts.get("plan", 0),
        },
    )
    ctx.set_progress(percent=100, message="stack update complete")
