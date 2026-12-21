"""Optional Russian translation of brief inputs through the shared AI layer."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from radar.ai.client import AiClient
from radar.ai.config import load_ai_config
from radar.core.db import Database
from radar.core.errors import ConfigError

from .config import BriefConfig
from .repository import BriefStory, StackAction, StackPatch

MIN_EXCERPT_LENGTH = 25


@dataclass(frozen=True, slots=True)
class TranslationReport:
    translated_count: int = 0
    cached_count: int = 0
    skipped_reason: str | None = None
    error: str | None = None


def plain_excerpt(text: str, max_chars: int) -> str:
    """Same truncation rules as make_excerpt, but raw (unescaped) for AI input."""
    plain = " ".join(text.split())
    if not plain or len(plain) < MIN_EXCERPT_LENGTH:
        return ""
    if len(plain) <= max_chars:
        return plain
    cut = plain[:max_chars]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip(" ,.;:—–-")
    return cut + "…"


def _make_client(db: Database, *, config: BriefConfig) -> tuple[AiClient | None, TranslationReport]:
    del config
    try:
        ai_config = load_ai_config()
    except ConfigError as exc:
        return None, TranslationReport(skipped_reason="config_error", error=str(exc))
    if not ai_config.enabled:
        return None, TranslationReport(skipped_reason="disabled")
    if not ai_config.api_key():
        return None, TranslationReport(skipped_reason="no_api_key")
    return AiClient(ai_config, db, module="brief"), TranslationReport()


async def translate_texts_with_brief_ai(
    db: Database,
    texts: list[str],
    *,
    config: BriefConfig,
    now: datetime,
    operation: str = "translate_brief",
    client: AiClient | None = None,
) -> tuple[dict[str, str], TranslationReport]:
    if not config.translate:
        return {}, TranslationReport(skipped_reason="disabled")
    if client is None:
        client, initial = _make_client(db, config=config)
        if client is None:
            return {}, initial
    outcome = await client.translate_texts(
        texts,
        target_lang="ru",
        operation=operation,
        now=now,
    )
    report = TranslationReport(
        translated_count=outcome.translated_count,
        cached_count=outcome.cached_count,
        skipped_reason=outcome.skipped_reason,
        error=outcome.error,
    )
    return outcome.translations, report


async def translate_brief_inputs(
    db: Database,
    *,
    stories: list[BriefStory],
    stack_actions: tuple[StackAction, ...],
    stack_plan: tuple[StackAction, ...],
    stack_patches: tuple[StackPatch, ...],
    config: BriefConfig,
    now: datetime,
    client: AiClient | None = None,
) -> tuple[
    list[BriefStory],
    tuple[StackAction, ...],
    tuple[StackAction, ...],
    tuple[StackPatch, ...],
    TranslationReport,
]:
    if not config.translate:
        return (
            stories,
            stack_actions,
            stack_plan,
            stack_patches,
            TranslationReport(skipped_reason="disabled"),
        )

    texts: list[str] = []
    story_excerpts: dict[int, str] = {}
    for story in stories:
        texts.append(story.title)
        excerpt = plain_excerpt(story.primary_text, config.excerpt_chars)
        story_excerpts[story.story_id] = excerpt
        if excerpt:
            texts.append(excerpt)
    for action in (*stack_actions, *stack_plan):
        texts.append(action.title)
    for patch in stack_patches:
        texts.append(patch.title)

    mapping, report = await translate_texts_with_brief_ai(
        db,
        texts,
        config=config,
        now=now,
        operation="translate_brief",
        client=client,
    )
    if not mapping:
        return stories, stack_actions, stack_plan, stack_patches, report

    translated_stories: list[BriefStory] = []
    for story in stories:
        new_title = mapping.get(story.title, story.title)
        excerpt = story_excerpts.get(story.story_id, "")
        new_text = mapping.get(excerpt, story.primary_text) if excerpt else story.primary_text
        if new_title != story.title or new_text != story.primary_text:
            translated_stories.append(replace(story, title=new_title, primary_text=new_text))
        else:
            translated_stories.append(story)

    def translate_action(action: StackAction) -> StackAction:
        new_title = mapping.get(action.title)
        return replace(action, title=new_title) if new_title else action

    def translate_patch(patch: StackPatch) -> StackPatch:
        new_title = mapping.get(patch.title)
        return replace(patch, title=new_title) if new_title else patch

    return (
        translated_stories,
        tuple(translate_action(action) for action in stack_actions),
        tuple(translate_action(action) for action in stack_plan),
        tuple(translate_patch(patch) for patch in stack_patches),
        report,
    )
