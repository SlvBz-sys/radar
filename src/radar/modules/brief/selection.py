"""Deterministic selection and Markdown-ready preparation for the daily brief."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .config import BriefConfig
from .repository import BriefStory

CONTOUR_LABELS: dict[str, str] = {
    "ai": "AI и технологии",
    "homelab": "Homelab / Linux",
    "devops": "Linux / DevOps",
    "windows-corp": "Windows / корпоративный",
    "patches": "Патчи",
}

CONTOUR_ICONS: dict[str, str] = {
    "ai": "🤖",
    "homelab": "🏠",
    "devops": "🐧",
    "windows-corp": "🪟",
    "patches": "🩹",
}

MONTHS_GENITIVE_RU = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

_MARKDOWN_SPECIAL = re.compile(r"([\\\[\]*_`])")


@dataclass(frozen=True, slots=True)
class BriefItem:
    story_id: int
    link_md: str
    excerpt: str
    meta: str


@dataclass(frozen=True, slots=True)
class BriefContent:
    date_iso: str
    title_date: str
    lookback_hours: int
    ai: tuple[BriefItem, ...]
    contour_id: str
    contour_label: str
    contour_icon: str
    contour_items: tuple[BriefItem, ...]
    weak_signal: tuple[BriefItem, ...]
    patches: tuple[str, ...]
    has_content: bool


def escape_markdown_text(text: str) -> str:
    return _MARKDOWN_SPECIAL.sub(r"\\\1", text)


def _safe_url(url: str) -> str:
    return url.strip().replace(" ", "%20").replace("<", "%3C").replace(">", "%3E")


def _link_md(title: str, url: str | None) -> str:
    escaped = escape_markdown_text(title.strip() or "Без заголовка")
    if url:
        return f"[{escaped}](<{_safe_url(url)}>)"
    return f"**{escaped}**"


def make_excerpt(text: str, max_chars: int) -> str:
    plain = " ".join(text.split())
    if not plain:
        return ""
    if len(plain) <= max_chars:
        return escape_markdown_text(plain)
    cut = plain[:max_chars]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip(" ,.;:—–-")
    return escape_markdown_text(cut) + "…"


def _plural_ru(value: int, one: str, few: str, many: str) -> str:
    number = abs(value)
    last_two = number % 100
    last_one = number % 10
    if 11 <= last_two <= 14:
        return many
    if last_one == 1:
        return one
    if 2 <= last_one <= 4:
        return few
    return many


def sources_label(count: int) -> str:
    return f"{count} {_plural_ru(count, 'источник', 'источника', 'источников')}"


def format_russian_date(local_date: date) -> str:
    return f"{local_date.day} {MONTHS_GENITIVE_RU[local_date.month - 1]} {local_date.year}"


def contour_label(contour_id: str) -> str:
    return CONTOUR_LABELS.get(contour_id, contour_id.replace("-", " ").capitalize())


def contour_icon(contour_id: str) -> str:
    return CONTOUR_ICONS.get(contour_id, "🧭")


def _story_order(story: BriefStory) -> tuple[float, int, float, int]:
    return (-story.score, -story.source_count, -story.last_seen_at.timestamp(), story.story_id)


def _make_item(story: BriefStory, config: BriefConfig, *, weak: bool = False) -> BriefItem:
    meta_parts: list[str] = []
    if weak and story.topic_trend_score > 0:
        meta_parts.append(f"тренд темы {story.topic_trend_score:.0f}")
    meta_parts.append(sources_label(story.source_count))
    if story.topic_label:
        meta_parts.append(f"тема «{escape_markdown_text(story.topic_label)}»")
    if story.duplicate_count > 0:
        meta_parts.append(f"дублей: {story.duplicate_count}")
    meta_parts.append(f"score {story.score:.1f}")
    if not weak and story.topic_trend_score >= config.weak_signal_min_trend:
        meta_parts.append(f"тренд темы {story.topic_trend_score:.0f}")
    return BriefItem(
        story_id=story.story_id,
        link_md=_link_md(story.title, story.url),
        excerpt=make_excerpt(story.primary_text, config.excerpt_chars),
        meta=" · ".join(meta_parts),
    )


def build_brief_content(
    stories: list[BriefStory],
    *,
    now: datetime,
    config: BriefConfig,
) -> BriefContent:
    local_date = now.astimezone(ZoneInfo(config.timezone)).date()
    ordered = sorted(stories, key=_story_order)
    used: set[int] = set()

    ai_stories = [story for story in ordered if story.contour == "ai"]
    ai_selected = ai_stories[: config.ai_limit]
    used.update(story.story_id for story in ai_selected)

    day_contour = config.contour_by_weekday[local_date.weekday()]
    contour_stories = [
        story for story in ordered if story.contour == day_contour and story.story_id not in used
    ]
    contour_selected = contour_stories[: config.contour_limit]
    used.update(story.story_id for story in contour_selected)

    patch_topics = set(config.patch_topics)
    weak_candidates = [
        story
        for story in ordered
        if story.story_id not in used
        and story.topic_id not in patch_topics
        and story.source_count <= config.weak_signal_max_sources
        and story.topic_trend_score >= config.weak_signal_min_trend
    ]
    weak_candidates.sort(key=lambda story: (-story.topic_trend_score, -story.score, story.story_id))
    weak_selected = weak_candidates[: config.weak_signal_limit]
    used.update(story.story_id for story in weak_selected)

    patch_stories = [story for story in ordered if story.topic_id in patch_topics]
    patch_links = tuple(
        _link_md(story.title, story.url) for story in patch_stories[: config.patches_limit]
    )

    ai_items = tuple(_make_item(story, config) for story in ai_selected)
    contour_items = tuple(_make_item(story, config) for story in contour_selected)
    weak_items = tuple(_make_item(story, config, weak=True) for story in weak_selected)
    has_content = bool(ai_items or contour_items or weak_items or patch_links)
    return BriefContent(
        date_iso=local_date.isoformat(),
        title_date=format_russian_date(local_date),
        lookback_hours=config.lookback_hours,
        ai=ai_items,
        contour_id=day_contour,
        contour_label=contour_label(day_contour),
        contour_icon=contour_icon(day_contour),
        contour_items=contour_items,
        weak_signal=weak_items,
        patches=patch_links,
        has_content=has_content,
    )
