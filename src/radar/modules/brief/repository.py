"""Read-only repository for brief inputs from the processing public views."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from radar.core.db import Database
from radar.core.timeutil import format_utc, parse_utc

STORIES_QUERY = """
SELECT
    s.story_id,
    s.story_key,
    s.title,
    s.primary_url,
    s.primary_source_id,
    s.primary_topic_id,
    s.primary_topic_label,
    s.contour,
    s.language,
    s.first_seen_at,
    s.last_seen_at,
    s.item_count,
    s.unique_item_count,
    s.duplicate_count,
    s.source_count,
    s.score,
    s.velocity,
    s.primary_text,
    COALESCE(t.trend_score, 0.0) AS topic_trend_score,
    COALESCE(t.zscore, 0.0) AS topic_zscore,
    COALESCE(t.acceleration, 0.0) AS topic_acceleration
FROM processing_stories_v1 AS s
LEFT JOIN processing_topics_v1 AS t ON t.topic_id = s.primary_topic_id
WHERE s.last_seen_at >= ?
ORDER BY s.score DESC, s.source_count DESC, s.story_id ASC
"""


@dataclass(frozen=True, slots=True)
class StackAction:
    alert_id: int
    item_name: str
    item_version: str | None
    contour: str
    kind: str
    severity: str
    title: str
    url: str | None
    reason: str
    installed_version: str | None
    candidate_version: str | None
    published_at: datetime | None


@dataclass(frozen=True, slots=True)
class StackPatch:
    alert_id: int
    item_name: str
    title: str
    url: str | None
    reason: str
    published_at: datetime | None


@dataclass(frozen=True, slots=True)
class BriefStory:
    story_id: int
    story_key: str
    title: str
    url: str | None
    source_id: str
    topic_id: str | None
    topic_label: str | None
    contour: str | None
    language: str
    first_seen_at: datetime
    last_seen_at: datetime
    item_count: int
    unique_item_count: int
    duplicate_count: int
    source_count: int
    score: float
    velocity: float
    primary_text: str
    topic_trend_score: float
    topic_zscore: float
    topic_acceleration: float


def _optional_str(value: object) -> str | None:
    return str(value) if value is not None else None


def _parse_time(value: object, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"Expected UTC timestamp for {field_name}")
    return parse_utc(value)


@dataclass(frozen=True, slots=True)
class BriefItemRecord:
    section: str
    story_key: str
    story_id: int
    title: str
    url: str | None
    source_id: str
    topic_id: str | None
    contour: str | None


class FeedbackWeightsRepo:
    """Optional read access to feedback weight tables (absent when feedback is disabled)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def topic_weights(self) -> dict[str, float]:
        with self._db.read() as conn:
            if not _has_schema_object(conn, "table", "mod_feedback_topic_weights"):
                return {}
            rows = conn.execute(
                "SELECT topic_id, weight FROM mod_feedback_topic_weights"
            ).fetchall()
        return {str(row["topic_id"]): float(row["weight"]) for row in rows}

    def source_weights(self) -> dict[str, float]:
        with self._db.read() as conn:
            if not _has_schema_object(conn, "table", "mod_feedback_source_weights"):
                return {}
            rows = conn.execute(
                "SELECT source_id, weight FROM mod_feedback_source_weights"
            ).fetchall()
        return {str(row["source_id"]): float(row["weight"]) for row in rows}


class BriefRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def replace_brief_items(
        self,
        *,
        note_path: str,
        date_iso: str,
        items: list[BriefItemRecord],
        now: datetime,
    ) -> None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_brief_items WHERE note_path = ?", (note_path,))
            conn.executemany(
                "INSERT INTO mod_brief_items ("
                "note_path, date_iso, section, story_key, story_id, title, url, source_id, "
                "topic_id, contour, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        note_path,
                        date_iso,
                        item.section,
                        item.story_key,
                        item.story_id,
                        item.title,
                        item.url,
                        item.source_id,
                        item.topic_id,
                        item.contour,
                        now_s,
                    )
                    for item in items
                ],
            )

    def load_recent_stories(self, *, cutoff: datetime) -> list[BriefStory]:
        with self._db.read() as conn:
            rows = conn.execute(STORIES_QUERY, (format_utc(cutoff),)).fetchall()
        stories: list[BriefStory] = []
        for row in rows:
            stories.append(
                BriefStory(
                    story_id=int(row["story_id"]),
                    story_key=str(row["story_key"]),
                    title=str(row["title"]),
                    url=_optional_str(row["primary_url"]),
                    source_id=str(row["primary_source_id"]),
                    topic_id=_optional_str(row["primary_topic_id"]),
                    topic_label=_optional_str(row["primary_topic_label"]),
                    contour=_optional_str(row["contour"]),
                    language=str(row["language"]),
                    first_seen_at=_parse_time(row["first_seen_at"], "first_seen_at"),
                    last_seen_at=_parse_time(row["last_seen_at"], "last_seen_at"),
                    item_count=int(row["item_count"]),
                    unique_item_count=int(row["unique_item_count"]),
                    duplicate_count=int(row["duplicate_count"]),
                    source_count=int(row["source_count"]),
                    score=float(row["score"]),
                    velocity=float(row["velocity"]),
                    primary_text=_optional_str(row["primary_text"]) or "",
                    topic_trend_score=float(row["topic_trend_score"]),
                    topic_zscore=float(row["topic_zscore"]),
                    topic_acceleration=float(row["topic_acceleration"]),
                )
            )
        return stories


def is_processing_views_missing(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "no such table" in message or "no such view" in message


def _has_schema_object(conn: sqlite3.Connection, kind: str, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?",
        (kind, name),
    ).fetchone()
    return row is not None


def _row_time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    return parse_utc(value)


def _row_str(value: object) -> str | None:
    return str(value) if value is not None else None


class StackBriefRepo:
    """Optional read access to stack module public views (absent when stack is disabled)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def has_inventory(self) -> bool:
        with self._db.read() as conn:
            if not _has_schema_object(conn, "table", "mod_stack_items"):
                return False
            if not _has_schema_object(conn, "view", "stack_alerts_v1"):
                return False
            row = conn.execute("SELECT COUNT(*) AS n FROM mod_stack_items").fetchone()
            return row is not None and int(row["n"]) > 0

    def load_actions(self, severity: str, *, limit: int) -> list[StackAction]:
        if limit <= 0:
            return []
        with self._db.read() as conn:
            if not _has_schema_object(conn, "view", "stack_alerts_v1"):
                return []
            rows = conn.execute(
                "SELECT alert_id, item_name, item_version, contour, kind, severity, title, url, "
                "reason, installed_version, candidate_version, published_at "
                "FROM stack_alerts_v1 WHERE severity = ? AND kind <> 'patch' "
                "ORDER BY COALESCE(published_at, '') DESC, alert_id ASC LIMIT ?",
                (severity, limit),
            ).fetchall()
        return [
            StackAction(
                alert_id=int(row["alert_id"]),
                item_name=str(row["item_name"]),
                item_version=_row_str(row["item_version"]),
                contour=str(row["contour"]),
                kind=str(row["kind"]),
                severity=str(row["severity"]),
                title=str(row["title"]),
                url=_row_str(row["url"]),
                reason=str(row["reason"]),
                installed_version=_row_str(row["installed_version"]),
                candidate_version=_row_str(row["candidate_version"]),
                published_at=_row_time(row["published_at"]),
            )
            for row in rows
        ]

    def load_patches(self, *, limit: int) -> list[StackPatch]:
        if limit <= 0:
            return []
        with self._db.read() as conn:
            if not _has_schema_object(conn, "view", "stack_patches_v1"):
                return []
            rows = conn.execute(
                "SELECT alert_id, item_name, title, url, reason, published_at "
                "FROM stack_patches_v1 ORDER BY COALESCE(published_at, '') DESC, alert_id ASC "
                "LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            StackPatch(
                alert_id=int(row["alert_id"]),
                item_name=str(row["item_name"]),
                title=str(row["title"]),
                url=_row_str(row["url"]),
                reason=str(row["reason"]),
                published_at=_row_time(row["published_at"]),
            )
            for row in rows
        ]
