"""SQL repository for processing module tables (never touches core tables except raw reads)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import datetime

from radar.core.db import Database
from radar.core.timeutil import format_utc, parse_utc

from .models import (
    ExtractedDocument,
    ProcessingSummary,
    RawItem,
    StoredDocument,
    StoryRecord,
    StorySummary,
    TopicDailyRecord,
    TopicScoreRecord,
    TopicSummary,
)
from .taxonomy import Taxonomy

PENDING_SQL = """
SELECT r.id, r.source_id, r.external_id, r.url, r.title, r.summary, r.author,
       r.published_at, r.first_seen_at, r.revision, r.raw_payload
FROM raw_items AS r
LEFT JOIN mod_processing_documents AS d ON d.raw_item_id = r.id
WHERE d.raw_item_id IS NULL OR d.processed_revision <> r.revision
ORDER BY r.first_seen_at ASC, r.id ASC
LIMIT ?
"""


def _optional_time(value: object, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Expected timestamp string for {field_name}")
    return parse_utc(value)


def _required_time(value: object, field_name: str) -> datetime:
    parsed = _optional_time(value, field_name)
    if parsed is None:
        raise ValueError(f"Missing timestamp {field_name}")
    return parsed


def _optional_str(value: object) -> str | None:
    return str(value) if value is not None else None


def _row_to_raw_item(row: sqlite3.Row) -> RawItem:
    return RawItem(
        id=int(row["id"]),
        source_id=str(row["source_id"]),
        external_id=str(row["external_id"]),
        url=_optional_str(row["url"]),
        title=_optional_str(row["title"]),
        summary=_optional_str(row["summary"]),
        author=_optional_str(row["author"]),
        published_at=_optional_time(row["published_at"], "published_at"),
        first_seen_at=_required_time(row["first_seen_at"], "first_seen_at"),
        revision=int(row["revision"]),
        raw_payload=str(row["raw_payload"]),
    )


class ProcessingRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def reset_derived(self) -> None:
        """Clear all derived processing data (used by mode=full)."""
        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_processing_story_items")
            conn.execute("DELETE FROM mod_processing_stories")
            conn.execute("DELETE FROM mod_processing_topic_scores")
            conn.execute("DELETE FROM mod_processing_topic_daily")
            conn.execute("DELETE FROM mod_processing_item_topics")
            conn.execute("DELETE FROM mod_processing_item_entities")
            conn.execute("DELETE FROM mod_processing_item_versions")
            conn.execute("DELETE FROM mod_processing_documents")
            conn.execute("DELETE FROM mod_processing_meta")

    def upsert_topics(self, taxonomy: Taxonomy, *, now: datetime) -> None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            for topic in taxonomy.topics:
                conn.execute(
                    "INSERT INTO mod_processing_topics (topic_id, label, contour, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(topic_id) DO UPDATE SET label = excluded.label, "
                    "contour = excluded.contour, updated_at = excluded.updated_at",
                    (topic.id, topic.label, topic.contour, now_s),
                )

    def load_source_tags(self) -> dict[str, tuple[str, ...]]:
        with self._db.read() as conn:
            rows = conn.execute("SELECT id, tags_json FROM sources ORDER BY id").fetchall()
        result: dict[str, tuple[str, ...]] = {}
        for row in rows:
            try:
                parsed: object = json.loads(str(row["tags_json"]))
            except json.JSONDecodeError:
                parsed = []
            tags = tuple(str(item) for item in parsed) if isinstance(parsed, list) else ()
            result[str(row["id"])] = tags
        return result

    def count_pending(self) -> int:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM raw_items AS r "
                "LEFT JOIN mod_processing_documents AS d ON d.raw_item_id = r.id "
                "WHERE d.raw_item_id IS NULL OR d.processed_revision <> r.revision"
            ).fetchone()
        return int(row["n"]) if row is not None else 0

    def fetch_pending(self, *, limit: int) -> list[RawItem]:
        with self._db.read() as conn:
            rows = conn.execute(PENDING_SQL, (limit,)).fetchall()
        return [_row_to_raw_item(row) for row in rows]

    def save_extracted_batch(self, documents: Sequence[ExtractedDocument]) -> None:
        if not documents:
            return
        with self._db.write() as conn:
            for doc in documents:
                params = (
                    doc.raw_item_id,
                    doc.source_id,
                    doc.processed_revision,
                    doc.processed_at,
                    format_utc(doc.effective_at),
                    format_utc(doc.published_at) if doc.published_at is not None else None,
                    doc.title_clean,
                    doc.clean_text,
                    doc.language,
                    doc.canonical_url,
                    doc.url_hash,
                    doc.title_hash,
                    doc.content_hash,
                )
                conn.execute(
                    "INSERT INTO mod_processing_documents ("
                    "raw_item_id, source_id, processed_revision, processed_at, effective_at, "
                    "published_at, title_clean, clean_text, language, canonical_url, url_hash, "
                    "title_hash, content_hash"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(raw_item_id) DO UPDATE SET "
                    "source_id = excluded.source_id, "
                    "processed_revision = excluded.processed_revision, "
                    "processed_at = excluded.processed_at, "
                    "effective_at = excluded.effective_at, "
                    "published_at = excluded.published_at, "
                    "title_clean = excluded.title_clean, "
                    "clean_text = excluded.clean_text, "
                    "language = excluded.language, "
                    "canonical_url = excluded.canonical_url, "
                    "url_hash = excluded.url_hash, "
                    "title_hash = excluded.title_hash, "
                    "content_hash = excluded.content_hash",
                    params,
                )
                conn.execute(
                    "DELETE FROM mod_processing_item_topics WHERE raw_item_id = ?",
                    (doc.raw_item_id,),
                )
                conn.executemany(
                    "INSERT INTO mod_processing_item_topics "
                    "(raw_item_id, topic_id, confidence, matched_terms_json) "
                    "VALUES (?, ?, ?, ?)",
                    [
                        (
                            doc.raw_item_id,
                            topic.topic_id,
                            topic.confidence,
                            json.dumps(
                                list(topic.matched_terms), ensure_ascii=False, separators=(",", ":")
                            ),
                        )
                        for topic in doc.topics
                    ],
                )
                conn.execute(
                    "DELETE FROM mod_processing_item_entities WHERE raw_item_id = ?",
                    (doc.raw_item_id,),
                )
                conn.executemany(
                    "INSERT INTO mod_processing_item_entities "
                    "(raw_item_id, entity_key, entity_type, display_name, confidence) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [
                        (
                            doc.raw_item_id,
                            entity.entity_key,
                            entity.entity_type,
                            entity.display_name,
                            entity.confidence,
                        )
                        for entity in doc.entities
                    ],
                )
                conn.execute(
                    "DELETE FROM mod_processing_item_versions WHERE raw_item_id = ?",
                    (doc.raw_item_id,),
                )
                conn.executemany(
                    "INSERT INTO mod_processing_item_versions "
                    "(raw_item_id, product_key, product_name, version) VALUES (?, ?, ?, ?)",
                    [
                        (
                            doc.raw_item_id,
                            version.product_key,
                            version.product_name,
                            version.version,
                        )
                        for version in doc.versions
                    ],
                )

    def load_active_documents(self, *, cutoff: datetime) -> list[StoredDocument]:
        cutoff_s = format_utc(cutoff)
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT raw_item_id, source_id, processed_revision, effective_at, published_at, "
                "title_clean, clean_text, language, canonical_url, url_hash, title_hash, "
                "content_hash FROM mod_processing_documents WHERE effective_at >= ? "
                "ORDER BY effective_at ASC, raw_item_id ASC",
                (cutoff_s,),
            ).fetchall()
            topic_rows = conn.execute(
                "SELECT it.raw_item_id, it.topic_id, it.confidence "
                "FROM mod_processing_item_topics AS it "
                "JOIN mod_processing_documents AS d ON d.raw_item_id = it.raw_item_id "
                "WHERE d.effective_at >= ? ORDER BY it.raw_item_id, it.topic_id",
                (cutoff_s,),
            ).fetchall()
            entity_rows = conn.execute(
                "SELECT ie.raw_item_id, ie.entity_key "
                "FROM mod_processing_item_entities AS ie "
                "JOIN mod_processing_documents AS d ON d.raw_item_id = ie.raw_item_id "
                "WHERE d.effective_at >= ? ORDER BY ie.raw_item_id, ie.entity_key",
                (cutoff_s,),
            ).fetchall()

        topics_by_item: dict[int, dict[str, float]] = {}
        for row in topic_rows:
            topics_by_item.setdefault(int(row["raw_item_id"]), {})[str(row["topic_id"])] = float(
                row["confidence"]
            )
        entities_by_item: dict[int, list[str]] = {}
        for row in entity_rows:
            entities_by_item.setdefault(int(row["raw_item_id"]), []).append(str(row["entity_key"]))

        documents: list[StoredDocument] = []
        for row in rows:
            raw_id = int(row["raw_item_id"])
            documents.append(
                StoredDocument(
                    raw_item_id=raw_id,
                    source_id=str(row["source_id"]),
                    processed_revision=int(row["processed_revision"]),
                    effective_at=_required_time(row["effective_at"], "effective_at"),
                    published_at=_optional_time(row["published_at"], "published_at"),
                    title_clean=str(row["title_clean"]),
                    clean_text=str(row["clean_text"]),
                    language=str(row["language"]),
                    canonical_url=_optional_str(row["canonical_url"]),
                    url_hash=_optional_str(row["url_hash"]),
                    title_hash=str(row["title_hash"]),
                    content_hash=str(row["content_hash"]),
                    topics=topics_by_item.get(raw_id, {}),
                    entities=tuple(entities_by_item.get(raw_id, ())),
                )
            )
        return documents

    def load_topic_occurrences(self) -> list[tuple[str, datetime, str]]:
        """Return (topic_id, effective_at, source_id) for every extracted document topic."""
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT it.topic_id, d.effective_at, d.source_id "
                "FROM mod_processing_item_topics AS it "
                "JOIN mod_processing_documents AS d ON d.raw_item_id = it.raw_item_id "
                "ORDER BY it.topic_id, d.effective_at, d.raw_item_id"
            ).fetchall()
        return [
            (
                str(row["topic_id"]),
                _required_time(row["effective_at"], "effective_at"),
                str(row["source_id"]),
            )
            for row in rows
        ]

    def replace_active_layer(
        self,
        *,
        stories: Sequence[StoryRecord],
        topic_scores: Sequence[TopicScoreRecord],
        topic_daily: Sequence[TopicDailyRecord],
        meta: dict[str, object],
        now: datetime,
    ) -> None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_processing_story_items")
            conn.execute("DELETE FROM mod_processing_stories")
            for story in stories:
                conn.execute(
                    "INSERT INTO mod_processing_stories ("
                    "id, story_key, state, title, primary_raw_item_id, primary_topic_id, "
                    "contour, language, first_seen_at, last_seen_at, item_count, "
                    "unique_item_count, duplicate_count, source_count, score, velocity, "
                    "score_breakdown_json, created_at, updated_at"
                    ") VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        story.id,
                        story.story_key,
                        story.title,
                        story.primary_raw_item_id,
                        story.primary_topic_id,
                        story.contour,
                        story.language,
                        story.first_seen_at,
                        story.last_seen_at,
                        story.item_count,
                        story.unique_item_count,
                        story.duplicate_count,
                        story.source_count,
                        story.score,
                        story.velocity,
                        story.score_breakdown_json,
                        story.created_at,
                        story.updated_at,
                    ),
                )
                conn.executemany(
                    "INSERT INTO mod_processing_story_items "
                    "(raw_item_id, story_id, similarity, is_primary, is_duplicate, added_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (
                            member.raw_item_id,
                            story.id,
                            member.similarity,
                            1 if member.is_primary else 0,
                            1 if member.is_duplicate else 0,
                            member.added_at,
                        )
                        for member in story.members
                    ],
                )

            conn.execute("DELETE FROM mod_processing_topic_scores")
            conn.execute("DELETE FROM mod_processing_topic_daily")
            conn.executemany(
                "INSERT INTO mod_processing_topic_scores ("
                "topic_id, computed_at, mentions_24h, mentions_prev_24h, distinct_sources_24h, "
                "baseline_mean, baseline_std, zscore, velocity, acceleration, trend_score"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        score.topic_id,
                        score.computed_at,
                        score.mentions_24h,
                        score.mentions_prev_24h,
                        score.distinct_sources_24h,
                        score.baseline_mean,
                        score.baseline_std,
                        score.zscore,
                        score.velocity,
                        score.acceleration,
                        score.trend_score,
                    )
                    for score in topic_scores
                ],
            )
            conn.executemany(
                "INSERT INTO mod_processing_topic_daily "
                "(topic_id, day, mentions, distinct_sources) VALUES (?, ?, ?, ?)",
                [
                    (row.topic_id, row.day, row.mentions, row.distinct_sources)
                    for row in topic_daily
                ],
            )
            for key, value in sorted(meta.items()):
                conn.execute(
                    "INSERT INTO mod_processing_meta (key, value_json, updated_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                    "value_json = excluded.value_json, updated_at = excluded.updated_at",
                    (key, json.dumps(value, ensure_ascii=False, separators=(",", ":")), now_s),
                )

    def load_summary(
        self,
        *,
        cutoff: datetime,
        top_stories: int = 10,
        top_topics: int = 10,
    ) -> ProcessingSummary:
        cutoff_s = format_utc(cutoff)
        with self._db.read() as conn:
            total_docs = int(
                conn.execute("SELECT COUNT(*) AS n FROM mod_processing_documents").fetchone()["n"]
            )
            active_docs = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM mod_processing_documents WHERE effective_at >= ?",
                    (cutoff_s,),
                ).fetchone()["n"]
            )
            active_stories = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM mod_processing_stories WHERE state = 'active'"
                ).fetchone()["n"]
            )
            duplicate_items = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM mod_processing_story_items WHERE is_duplicate = 1"
                ).fetchone()["n"]
            )
            topics_count = int(
                conn.execute("SELECT COUNT(*) AS n FROM mod_processing_topics").fetchone()["n"]
            )
            pending = self.count_pending()
            story_rows = conn.execute(
                "SELECT id, title, score, item_count, source_count, duplicate_count, "
                "primary_topic_id FROM mod_processing_stories WHERE state = 'active' "
                "ORDER BY score DESC, last_seen_at DESC, id ASC LIMIT ?",
                (top_stories,),
            ).fetchall()
            topic_rows = conn.execute(
                "SELECT ts.topic_id, t.label, t.contour, ts.mentions_24h, ts.zscore, "
                "ts.acceleration, ts.trend_score FROM mod_processing_topic_scores AS ts "
                "JOIN mod_processing_topics AS t ON t.topic_id = ts.topic_id "
                "ORDER BY ts.trend_score DESC, ts.mentions_24h DESC, ts.topic_id ASC LIMIT ?",
                (top_topics,),
            ).fetchall()

        stories = tuple(
            StorySummary(
                story_id=int(row["id"]),
                title=str(row["title"]),
                score=float(row["score"]),
                item_count=int(row["item_count"]),
                source_count=int(row["source_count"]),
                duplicate_count=int(row["duplicate_count"]),
                primary_topic_id=_optional_str(row["primary_topic_id"]),
            )
            for row in story_rows
        )
        topics = tuple(
            TopicSummary(
                topic_id=str(row["topic_id"]),
                label=str(row["label"]),
                contour=str(row["contour"]),
                mentions_24h=int(row["mentions_24h"]),
                zscore=float(row["zscore"]),
                acceleration=float(row["acceleration"]),
                trend_score=float(row["trend_score"]),
            )
            for row in topic_rows
        )
        return ProcessingSummary(
            total_documents=total_docs,
            active_documents=active_docs,
            active_stories=active_stories,
            duplicate_items=duplicate_items,
            topics_tracked=topics_count,
            pending_documents=pending,
            stories=stories,
            topics=topics,
        )
