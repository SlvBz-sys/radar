"""Weekly review: deterministic summary from processing, stack and feedback tables."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from radar.core.contracts import JobContext
from radar.core.db import Database
from radar.core.errors import ConflictError
from radar.core.timeutil import format_utc

from .config import BriefConfig
from .selection import (
    KIND_LABELS,
    escape_markdown_text,
    format_russian_date,
)
from .translation import TranslationReport, translate_texts_with_brief_ai

SEVERITY_ICONS = {"act": "🔴", "plan": "🟡", "info": "⚪"}
REACTION_ICONS = {"up": "✅", "noise": "🔇", "follow": "👀"}


class WeeklyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True, slots=True)
class WeeklyStory:
    story_key: str
    title: str
    url: str | None
    link_md: str
    meta: str


@dataclass(frozen=True, slots=True)
class WeeklyTopic:
    topic_id: str
    label: str
    contour: str
    current: int
    previous: int
    delta: int
    detail: str


@dataclass(frozen=True, slots=True)
class WeeklyStackAlert:
    severity: str
    icon: str
    title: str
    url: str | None
    link_md: str
    reason: str
    meta: str


@dataclass(frozen=True, slots=True)
class WeeklyReaction:
    icon: str
    title: str
    url: str | None
    link_md: str
    meta: str


@dataclass(frozen=True, slots=True)
class WeeklyContent:
    week_label: str
    date_range: str
    stories: tuple[WeeklyStory, ...]
    risers: tuple[WeeklyTopic, ...]
    fallers: tuple[WeeklyTopic, ...]
    stack_alerts: tuple[WeeklyStackAlert, ...]
    reaction_counts: dict[str, int]
    reactions: tuple[WeeklyReaction, ...]
    has_content: bool


def _has_object(conn: sqlite3.Connection, kind: str, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?", (kind, name)
    ).fetchone()
    return row is not None


def _link_md(title: str, url: str | None) -> str:
    escaped = escape_markdown_text(title.strip() or "Без заголовка")
    if url:
        safe_url = url.strip().replace(" ", "%20").replace("<", "%3C").replace(">", "%3E")
        return f"[{escaped}](<{safe_url}>)"
    return f"**{escaped}**"


def _plural_sources(count: int) -> str:
    last_two = abs(count) % 100
    last_one = abs(count) % 10
    if 11 <= last_two <= 14:
        word = "источников"
    elif last_one == 1:
        word = "источник"
    elif 2 <= last_one <= 4:
        word = "источника"
    else:
        word = "источников"
    return f"{count} {word}"


def _plural_mentions(count: int) -> str:
    last_two = abs(count) % 100
    last_one = abs(count) % 10
    if 11 <= last_two <= 14:
        word = "упоминаний"
    elif last_one == 1:
        word = "упоминание"
    elif 2 <= last_one <= 4:
        word = "упоминания"
    else:
        word = "упоминаний"
    return f"{count} {word}"


def _load_stories(
    conn: sqlite3.Connection,
    *,
    limit: int,
) -> list[WeeklyStory]:
    if limit <= 0 or not _has_object(conn, "view", "processing_stories_v1"):
        return []
    rows = conn.execute(
        "SELECT story_key, title, primary_url, score, source_count, primary_topic_label, "
        "contour FROM processing_stories_v1 ORDER BY score DESC, source_count DESC, "
        "story_id ASC LIMIT ?",
        (limit,),
    ).fetchall()
    stories: list[WeeklyStory] = []
    for row in rows:
        meta_parts = [_plural_sources(int(row["source_count"]))]
        if row["primary_topic_label"] is not None:
            meta_parts.append(f"тема «{escape_markdown_text(str(row['primary_topic_label']))}»")
        if row["contour"] is not None:
            meta_parts.append(f"`{row['contour']}`")
        meta_parts.append(f"score {float(row['score']):.1f}")
        url = str(row["primary_url"]) if row["primary_url"] is not None else None
        stories.append(
            WeeklyStory(
                story_key=str(row["story_key"]),
                title=str(row["title"]),
                url=url,
                link_md=_link_md(str(row["title"]), url),
                meta=" · ".join(meta_parts),
            )
        )
    return stories


def _load_topics(
    conn: sqlite3.Connection,
    *,
    week_start: date,
    week_end: date,
    limit: int,
) -> tuple[list[WeeklyTopic], list[WeeklyTopic]]:
    if limit <= 0 or not _has_object(conn, "view", "processing_topic_daily_v1"):
        return [], []
    current_start = week_start
    previous_start = week_start - timedelta(days=7)
    previous_end = week_start - timedelta(days=1)
    rows = conn.execute(
        "SELECT topic_id, label, contour, day, mentions, distinct_sources "
        "FROM processing_topic_daily_v1 WHERE day >= ? AND day <= ?",
        (previous_start.isoformat(), week_end.isoformat()),
    ).fetchall()
    labels: dict[str, tuple[str, str]] = {}
    current: Counter[str] = Counter()
    previous: Counter[str] = Counter()
    max_sources: defaultdict[str, int] = defaultdict(int)
    for row in rows:
        topic_id = str(row["topic_id"])
        labels[topic_id] = (str(row["label"]), str(row["contour"]))
        day_value = date.fromisoformat(str(row["day"]))
        mentions = int(row["mentions"])
        if current_start <= day_value <= week_end:
            current[topic_id] += mentions
            max_sources[topic_id] = max(max_sources[topic_id], int(row["distinct_sources"]))
        elif previous_start <= day_value <= previous_end:
            previous[topic_id] += mentions

    topics: list[WeeklyTopic] = []
    for topic_id in sorted(set(current) | set(previous)):
        label, contour = labels[topic_id]
        cur = current[topic_id]
        prev = previous[topic_id]
        delta = cur - prev
        detail = (
            f"{_plural_mentions(cur)} (было {prev}, {delta:+d}), "
            f"источников за неделю: {max_sources[topic_id]}"
        )
        topics.append(
            WeeklyTopic(
                topic_id=topic_id,
                label=label,
                contour=contour,
                current=cur,
                previous=prev,
                delta=delta,
                detail=detail,
            )
        )
    risers = sorted(
        (topic for topic in topics if topic.delta > 0),
        key=lambda topic: (-topic.delta, -topic.current, topic.topic_id),
    )[:limit]
    fallers = sorted(
        (topic for topic in topics if topic.delta < 0),
        key=lambda topic: (topic.delta, -topic.current, topic.topic_id),
    )[:limit]
    return risers, fallers


def _load_stack(
    conn: sqlite3.Connection,
    *,
    limit: int,
) -> list[WeeklyStackAlert]:
    if limit <= 0 or not _has_object(conn, "view", "stack_alerts_v1"):
        return []
    rows = conn.execute(
        "SELECT severity, kind, title, url, reason, item_name, item_version "
        "FROM stack_alerts_v1 ORDER BY CASE severity WHEN 'act' THEN 0 "
        "WHEN 'plan' THEN 1 ELSE 2 END, COALESCE(published_at, '') DESC, alert_id ASC "
        "LIMIT ?",
        (limit,),
    ).fetchall()
    alerts: list[WeeklyStackAlert] = []
    for row in rows:
        severity = str(row["severity"])
        meta_parts = [escape_markdown_text(str(row["item_name"]))]
        if row["item_version"] is not None:
            meta_parts.append(f"установлено: {escape_markdown_text(str(row['item_version']))}")
        meta_parts.append(KIND_LABELS.get(str(row["kind"]), str(row["kind"])))
        title = str(row["title"])
        url = str(row["url"]) if row["url"] is not None else None
        alerts.append(
            WeeklyStackAlert(
                severity=severity,
                icon=SEVERITY_ICONS.get(severity, "•"),
                title=title,
                url=url,
                link_md=_link_md(title, url),
                reason=escape_markdown_text(str(row["reason"])),
                meta=" · ".join(meta_parts),
            )
        )
    return alerts


def _load_feedback(
    conn: sqlite3.Connection,
    *,
    week_start: date,
    week_end: date,
    limit: int,
) -> tuple[dict[str, int], list[WeeklyReaction]]:
    if not _has_object(conn, "table", "mod_feedback_reactions"):
        return {}, []
    start_path = f"{week_start.isoformat()}.md"
    end_path = f"{week_end.isoformat()}.md"
    count_rows = conn.execute(
        "SELECT kind, COUNT(*) AS n FROM mod_feedback_reactions "
        "WHERE note_path >= ? AND note_path <= ? GROUP BY kind",
        (start_path, end_path),
    ).fetchall()
    counts = {str(row["kind"]): int(row["n"]) for row in count_rows}
    reactions: list[WeeklyReaction] = []
    if limit > 0:
        rows = conn.execute(
            "SELECT kind, title, url, note_path FROM mod_feedback_reactions "
            "WHERE note_path >= ? AND note_path <= ? "
            "ORDER BY note_path DESC, item_ref ASC, tag ASC LIMIT ?",
            (start_path, end_path, limit),
        ).fetchall()
        for row in rows:
            kind = str(row["kind"])
            title = str(row["title"])
            url = str(row["url"]) if row["url"] is not None else None
            reactions.append(
                WeeklyReaction(
                    icon=REACTION_ICONS.get(kind, "•"),
                    title=title,
                    url=url,
                    link_md=_link_md(title, url),
                    meta=f"`{kind}` · {row['note_path']}",
                )
            )
    return counts, reactions


def build_weekly_content(
    db: Database,
    *,
    now: datetime,
    config: BriefConfig,
) -> WeeklyContent:
    local_date = now.astimezone(ZoneInfo(config.timezone)).date()
    week_end = local_date
    week_start = week_end - timedelta(days=6)
    iso = local_date.isocalendar()
    week_label = f"{iso.year}-W{iso.week:02d}"

    with db.read() as conn:
        stories = tuple(_load_stories(conn, limit=config.weekly_stories_limit))
        risers, fallers = _load_topics(
            conn,
            week_start=week_start,
            week_end=week_end,
            limit=config.weekly_topics_limit,
        )
        stack_alerts = tuple(_load_stack(conn, limit=config.weekly_stack_limit))
        reaction_counts, reactions = _load_feedback(
            conn,
            week_start=week_start,
            week_end=week_end,
            limit=config.weekly_feedback_limit,
        )
    has_content = bool(
        stories or risers or fallers or stack_alerts or reactions or any(reaction_counts.values())
    )
    return WeeklyContent(
        week_label=week_label,
        date_range=f"{format_russian_date(week_start)} — {format_russian_date(week_end)}",
        stories=stories,
        risers=tuple(risers),
        fallers=tuple(fallers),
        stack_alerts=stack_alerts,
        reaction_counts=reaction_counts,
        reactions=tuple(reactions),
        has_content=has_content,
    )


async def _translate_weekly_content(
    db: Database,
    content: WeeklyContent,
    *,
    config: BriefConfig,
    now: datetime,
) -> tuple[WeeklyContent, TranslationReport]:
    texts: list[str] = []
    texts.extend(story.title for story in content.stories)
    texts.extend(alert.title for alert in content.stack_alerts)
    texts.extend(reaction.title for reaction in content.reactions)
    mapping, report = await translate_texts_with_brief_ai(
        db,
        texts,
        config=config,
        now=now,
        operation="translate_weekly",
    )
    if not mapping:
        return content, report
    stories = tuple(
        replace(
            story,
            title=mapping.get(story.title, story.title),
            link_md=_link_md(mapping.get(story.title, story.title), story.url),
        )
        for story in content.stories
    )
    stack_alerts = tuple(
        replace(
            alert,
            title=mapping.get(alert.title, alert.title),
            link_md=_link_md(mapping.get(alert.title, alert.title), alert.url),
        )
        for alert in content.stack_alerts
    )
    reactions = tuple(
        replace(
            reaction,
            title=mapping.get(reaction.title, reaction.title),
            link_md=_link_md(mapping.get(reaction.title, reaction.title), reaction.url),
        )
        for reaction in content.reactions
    )
    return (
        replace(
            content,
            stories=stories,
            stack_alerts=stack_alerts,
            reactions=reactions,
        ),
        report,
    )


async def handle_brief_weekly(
    ctx: JobContext,
    payload: Any,
    *,
    config: BriefConfig,
) -> None:
    del payload
    now = ctx.clock.now()
    ctx.set_progress(percent=10, message="collecting weekly review data")
    content = build_weekly_content(ctx.db, now=now, config=config)
    content, translation = await _translate_weekly_content(
        ctx.db,
        content,
        config=config,
        now=now,
    )
    if translation.error:
        ctx.log.warning(
            "weekly translation fallback to original text: %s",
            translation.error,
            extra={"event": "weekly_translation_error"},
        )
    path = f"reviews/{content.week_label}.md"
    ctx.set_progress(percent=50, message=f"writing {path}")
    try:
        artifact = ctx.vault.create_note(
            owner="module:brief",
            path=path,
            template="brief:weekly.md.j2",
            context={
                "week_label": content.week_label,
                "date_range": content.date_range,
                "stories": content.stories,
                "risers": content.risers,
                "fallers": content.fallers,
                "stack_alerts": content.stack_alerts,
                "reaction_counts": content.reaction_counts,
                "reactions": content.reactions,
                "has_content": content.has_content,
            },
            frontmatter={
                "type": "radar-weekly",
                "generator": "brief",
                "owner": "module:brief",
                "week": content.week_label,
                "generated_at": format_utc(now),
            },
        )
    except ConflictError:
        ctx.log.info(
            "weekly review already exists; skipping: %s",
            path,
            extra={"event": "weekly_brief_already_exists", "brief_path": path},
        )
        ctx.set_progress(percent=100, message="weekly review already exists")
        return

    ctx.log.info(
        "weekly review created: %s (stories=%d risers=%d stack=%d reactions=%d)",
        artifact.path,
        len(content.stories),
        len(content.risers),
        len(content.stack_alerts),
        len(content.reactions),
        extra={
            "event": "weekly_brief_created",
            "brief_path": artifact.path,
            "weekly_stories": len(content.stories),
            "weekly_risers": len(content.risers),
            "weekly_stack": len(content.stack_alerts),
            "weekly_reactions": len(content.reactions),
        },
    )
    ctx.set_progress(percent=100, message="weekly review created")
