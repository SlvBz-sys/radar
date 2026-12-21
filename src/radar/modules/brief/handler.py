"""Job handler for ``brief.daily``: deterministic morning brief into the Obsidian vault."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from radar.core.contracts import JobContext
from radar.core.errors import ConflictError, PermanentJobError
from radar.core.timeutil import format_utc

from .config import BriefConfig
from .repository import BriefRepo, is_processing_views_missing
from .selection import build_brief_content


class BriefPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def handle_brief_daily(
    ctx: JobContext,
    payload: Any,
    *,
    config: BriefConfig,
) -> None:
    del payload
    now = ctx.clock.now()
    ctx.set_progress(percent=10, message="loading active stories")
    cutoff = now - timedelta(hours=config.lookback_hours)
    repo = BriefRepo(ctx.db)
    try:
        stories = repo.load_recent_stories(cutoff=cutoff)
    except sqlite3.OperationalError as exc:
        if is_processing_views_missing(exc):
            raise PermanentJobError(
                "brief.daily requires the processing module (processing_* views are missing); "
                "enable processing in config/modules.yaml"
            ) from exc
        raise

    ctx.check_cancelled()
    content = build_brief_content(stories, now=now, config=config)
    local_date = now.astimezone(ZoneInfo(config.timezone)).date()
    if local_date.isoformat() != content.date_iso:
        raise PermanentJobError("brief date calculation mismatch")
    path = f"{content.date_iso}.md"
    ctx.set_progress(percent=50, message=f"writing {path}")
    try:
        artifact = ctx.vault.create_note(
            owner="module:brief",
            path=path,
            template="brief:daily.md.j2",
            context={
                "title_date": content.title_date,
                "date_iso": content.date_iso,
                "lookback_hours": content.lookback_hours,
                "ai": content.ai,
                "contour_id": content.contour_id,
                "contour_label": content.contour_label,
                "contour_icon": content.contour_icon,
                "contour_items": content.contour_items,
                "weak_signal": content.weak_signal,
                "patches": content.patches,
                "has_content": content.has_content,
            },
            frontmatter={
                "type": "radar-brief",
                "generator": "brief",
                "owner": "module:brief",
                "date": content.date_iso,
                "generated_at": format_utc(now),
            },
        )
    except ConflictError:
        ctx.log.info(
            "daily brief already exists; skipping: %s",
            path,
            extra={"event": "brief_already_exists", "brief_path": path},
        )
        ctx.set_progress(percent=100, message="brief already exists")
        return

    ctx.log.info(
        "daily brief created: %s (ai=%d contour=%d weak=%d patches=%d)",
        artifact.path,
        len(content.ai),
        len(content.contour_items),
        len(content.weak_signal),
        len(content.patches),
        extra={
            "event": "brief_created",
            "brief_path": artifact.path,
            "ai_items": len(content.ai),
            "contour_items": len(content.contour_items),
            "weak_items": len(content.weak_signal),
            "patch_items": len(content.patches),
        },
    )
    ctx.set_progress(percent=100, message="brief created")
