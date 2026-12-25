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
from .repository import (
    BriefItemRecord,
    BriefRepo,
    FeedbackWeightsRepo,
    StackAction,
    StackBriefRepo,
    StackPatch,
    is_processing_views_missing,
)
from .selection import build_brief_content
from .translation import translate_brief_inputs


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
    stack_repo = StackBriefRepo(ctx.db)
    stack_inventory_present = stack_repo.has_inventory()
    stack_actions: tuple[StackAction, ...] = ()
    stack_plan: tuple[StackAction, ...] = ()
    stack_patches: tuple[StackPatch, ...] = ()
    if stack_inventory_present:
        stack_actions = tuple(stack_repo.load_actions("act", limit=config.stack_actions_limit))
        stack_plan = tuple(stack_repo.load_actions("plan", limit=config.stack_plan_limit))
        stack_patches = tuple(stack_repo.load_patches(limit=config.stack_patches_limit))
    feedback_repo = FeedbackWeightsRepo(ctx.db)
    topic_weights = feedback_repo.topic_weights()
    source_weights = feedback_repo.source_weights()
    # Select first and translate only the stories that actually made it into the brief.
    # Translating every recent story is wasteful and can exceed the job timeout.
    content = build_brief_content(
        stories,
        now=now,
        config=config,
        stack_actions=stack_actions,
        stack_plan=stack_plan,
        stack_patches=stack_patches,
        stack_inventory_present=stack_inventory_present,
        topic_weights=topic_weights,
        source_weights=source_weights,
    )
    selected_ids = {
        item.story_id for item in (*content.ai, *content.contour_items, *content.weak_signal)
    }
    if not stack_inventory_present:
        patch_topics = set(config.patch_topics)
        selected_ids.update(story.story_id for story in stories if story.topic_id in patch_topics)
    selected_stories = [story for story in stories if story.story_id in selected_ids]
    (
        selected_stories,
        stack_actions,
        stack_plan,
        stack_patches,
        translation,
    ) = await translate_brief_inputs(
        ctx.db,
        stories=selected_stories,
        stack_actions=stack_actions,
        stack_plan=stack_plan,
        stack_patches=stack_patches,
        config=config,
        now=now,
    )
    if translation.error:
        ctx.log.warning(
            "brief translation fallback to original text: %s",
            translation.error,
            extra={"event": "brief_translation_error"},
        )
    content = build_brief_content(
        selected_stories,
        now=now,
        config=config,
        stack_actions=stack_actions,
        stack_plan=stack_plan,
        stack_patches=stack_patches,
        stack_inventory_present=stack_inventory_present,
        topic_weights=topic_weights,
        source_weights=source_weights,
    )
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
                "stack_actions": content.stack_actions,
                "stack_plan": content.stack_plan,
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

    items: list[BriefItemRecord] = []
    for section, selected in (
        ("ai", content.ai),
        ("contour", content.contour_items),
        ("weak", content.weak_signal),
    ):
        for item in selected:
            items.append(
                BriefItemRecord(
                    section=section,
                    story_key=item.story_key,
                    story_id=item.story_id,
                    title=item.title,
                    url=item.url,
                    source_id=item.source_id,
                    topic_id=item.topic_id,
                    contour=item.contour,
                )
            )
    repo.replace_brief_items(
        note_path=path,
        date_iso=content.date_iso,
        items=items,
        now=now,
    )

    ctx.log.info(
        "daily brief created: %s (stack=%d/%d ai=%d contour=%d weak=%d patches=%d)",
        artifact.path,
        len(content.stack_actions),
        len(content.stack_plan),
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
            "stack_actions": len(content.stack_actions),
            "stack_plan": len(content.stack_plan),
        },
    )
    ctx.set_progress(percent=100, message="brief created")
