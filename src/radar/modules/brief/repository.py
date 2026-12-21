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
class BriefStory:
    story_id: int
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


class BriefRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def load_recent_stories(self, *, cutoff: datetime) -> list[BriefStory]:
        with self._db.read() as conn:
            rows = conn.execute(STORIES_QUERY, (format_utc(cutoff),)).fetchall()
        stories: list[BriefStory] = []
        for row in rows:
            stories.append(
                BriefStory(
                    story_id=int(row["story_id"]),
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
