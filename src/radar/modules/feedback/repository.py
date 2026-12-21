"""SQL repository for feedback reactions and derived weights."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Sequence
from datetime import datetime

from radar.core.db import Database
from radar.core.timeutil import format_utc

from .config import FeedbackConfig
from .models import BriefItemLog, DetectedReaction, FeedbackSummary


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def weight_for(up: int, follow: int, noise: int, config: FeedbackConfig) -> float:
    raw = 1.0 + config.up_weight * up + config.follow_weight * follow - config.noise_weight * noise
    return round(_clamp(raw, config.min_weight, config.max_weight), 4)


class FeedbackRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def has_brief_items_table(self) -> bool:
        with self._db.read() as conn:
            return _table_exists(conn, "mod_brief_items")

    def load_brief_items(self, note_path: str) -> list[BriefItemLog]:
        with self._db.read() as conn:
            if not _table_exists(conn, "mod_brief_items"):
                return []
            rows = conn.execute(
                "SELECT note_path, section, story_key, story_id, title, url, source_id, "
                "topic_id, contour FROM mod_brief_items WHERE note_path = ? "
                "ORDER BY id ASC",
                (note_path,),
            ).fetchall()
        return [
            BriefItemLog(
                note_path=str(row["note_path"]),
                section=str(row["section"]),
                story_key=str(row["story_key"]),
                story_id=int(row["story_id"]),
                title=str(row["title"]),
                url=str(row["url"]) if row["url"] is not None else None,
                source_id=str(row["source_id"]),
                topic_id=str(row["topic_id"]) if row["topic_id"] is not None else None,
                contour=str(row["contour"]) if row["contour"] is not None else None,
            )
            for row in rows
        ]

    def replace_note_reactions(
        self,
        *,
        note_path: str,
        reactions: Sequence[DetectedReaction],
        now: datetime,
    ) -> None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_feedback_reactions WHERE note_path = ?", (note_path,))
            conn.executemany(
                "INSERT OR REPLACE INTO mod_feedback_reactions ("
                "note_path, item_ref, tag, kind, story_key, story_id, title, url, source_id, "
                "topic_id, contour, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        reaction.note_path,
                        reaction.item_ref,
                        reaction.tag,
                        reaction.kind,
                        reaction.story_key,
                        reaction.story_id,
                        reaction.title,
                        reaction.url,
                        reaction.source_id,
                        reaction.topic_id,
                        reaction.contour,
                        now_s,
                    )
                    for reaction in reactions
                ],
            )

    def recompute_weights(self, config: FeedbackConfig, *, now: datetime) -> None:
        now_s = format_utc(now)
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT topic_id, source_id, tag FROM mod_feedback_reactions"
            ).fetchall()
        topic_counts: dict[str, Counter[str]] = {}
        source_counts: dict[str, Counter[str]] = {}
        for row in rows:
            tag = str(row["tag"])
            topic_id = str(row["topic_id"]) if row["topic_id"] is not None else None
            source_id = str(row["source_id"]) if row["source_id"] is not None else None
            if topic_id:
                topic_counts.setdefault(topic_id, Counter())[tag] += 1
            if source_id:
                source_counts.setdefault(source_id, Counter())[tag] += 1

        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_feedback_topic_weights")
            conn.execute("DELETE FROM mod_feedback_source_weights")
            for topic_id in sorted(topic_counts):
                counts = topic_counts[topic_id]
                up, noise, follow = counts["up"], counts["noise"], counts["follow"]
                conn.execute(
                    "INSERT INTO mod_feedback_topic_weights "
                    "(topic_id, up_count, noise_count, follow_count, weight, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        topic_id,
                        up,
                        noise,
                        follow,
                        weight_for(up, follow, noise, config),
                        now_s,
                    ),
                )
            for source_id in sorted(source_counts):
                counts = source_counts[source_id]
                up, noise, follow = counts["up"], counts["noise"], counts["follow"]
                conn.execute(
                    "INSERT INTO mod_feedback_source_weights "
                    "(source_id, up_count, noise_count, follow_count, weight, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        source_id,
                        up,
                        noise,
                        follow,
                        weight_for(up, follow, noise, config),
                        now_s,
                    ),
                )

    def load_summary(
        self,
        *,
        notes_scanned: int,
        note_errors: tuple[str, ...] = (),
        limit: int = 10,
    ) -> FeedbackSummary:
        with self._db.read() as conn:
            tag_rows = conn.execute(
                "SELECT tag, COUNT(*) AS n FROM mod_feedback_reactions GROUP BY tag"
            ).fetchall()
            counts = {str(row["tag"]): int(row["n"]) for row in tag_rows}
            topic_rows = conn.execute(
                "SELECT topic_id, weight, up_count, noise_count, follow_count "
                "FROM mod_feedback_topic_weights "
                "ORDER BY weight DESC, noise_count ASC, topic_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            source_rows = conn.execute(
                "SELECT source_id, weight, up_count, noise_count, follow_count "
                "FROM mod_feedback_source_weights "
                "ORDER BY weight DESC, noise_count ASC, source_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            topic_total = conn.execute(
                "SELECT COUNT(*) AS n FROM mod_feedback_topic_weights"
            ).fetchone()
            source_total = conn.execute(
                "SELECT COUNT(*) AS n FROM mod_feedback_source_weights"
            ).fetchone()
        return FeedbackSummary(
            notes_scanned=notes_scanned,
            reactions_total=sum(counts.values()),
            up_total=counts.get("up", 0),
            noise_total=counts.get("noise", 0),
            follow_total=counts.get("follow", 0),
            topics_tracked=int(topic_total["n"]) if topic_total is not None else 0,
            sources_tracked=int(source_total["n"]) if source_total is not None else 0,
            top_topics=tuple(
                (
                    str(row["topic_id"]),
                    float(row["weight"]),
                    int(row["up_count"]),
                    int(row["noise_count"]),
                    int(row["follow_count"]),
                )
                for row in topic_rows
            ),
            top_sources=tuple(
                (
                    str(row["source_id"]),
                    float(row["weight"]),
                    int(row["up_count"]),
                    int(row["noise_count"]),
                    int(row["follow_count"]),
                )
                for row in source_rows
            ),
            note_errors=note_errors,
        )
