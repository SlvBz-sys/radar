"""Processing pipelines: extraction batches and active-window story/trend rebuild."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta

from radar.core.db import Database
from radar.core.timeutil import format_utc

from .clustering import DocFeatures, cluster_documents
from .config import ProcessingConfig
from .extract import extract_document
from .models import (
    ExtractedDocument,
    ProcessingSummary,
    RawItem,
    StoryMemberRecord,
    StoryRecord,
)
from .repository import ProcessingRepo
from .scoring import compute_topic_metrics, score_story
from .taxonomy import Taxonomy


def extract_batch(
    raw_items: Sequence[RawItem],
    source_tags: dict[str, tuple[str, ...]],
    taxonomy: Taxonomy,
    stopwords: frozenset[str],
    config: ProcessingConfig,
    now: datetime,
) -> list[ExtractedDocument]:
    return [
        extract_document(
            raw,
            source_tags=source_tags.get(raw.source_id, ()),
            taxonomy=taxonomy,
            stopwords=stopwords,
            config=config,
            now=now,
        )
        for raw in raw_items
    ]


def rebuild_active_layer(
    db: Database,
    *,
    config: ProcessingConfig,
    taxonomy: Taxonomy,
    stopwords: frozenset[str],
    now: datetime,
) -> ProcessingSummary:
    """Rebuild active stories, topic scores and daily trend history from documents."""
    repo = ProcessingRepo(db)
    repo.upsert_topics(taxonomy, now=now)
    cutoff = now - timedelta(hours=config.story_window_hours)
    stored_documents = repo.load_active_documents(cutoff=cutoff)
    clusters = cluster_documents(
        stored_documents,
        stopwords=stopwords,
        story_threshold=config.story_threshold,
        duplicate_threshold=config.duplicate_threshold,
    )

    now_s = format_utc(now)
    stories: list[StoryRecord] = []
    for cluster in clusters:
        score = score_story(
            cluster,
            taxonomy,
            now=now,
            score_half_life_hours=config.score_half_life_hours,
        )
        primary_feature: DocFeatures = cluster.features[score.primary_member_index]
        members = tuple(
            StoryMemberRecord(
                raw_item_id=member.raw_item_id,
                similarity=member.similarity,
                is_primary=index == score.primary_member_index,
                is_duplicate=member.is_duplicate,
                added_at=now_s,
            )
            for index, member in enumerate(cluster.members)
        )
        first_member_id = min(member.raw_item_id for member in cluster.members)
        story_key = hashlib.sha256(f"story:{first_member_id}".encode()).hexdigest()
        stories.append(
            StoryRecord(
                id=cluster.id,
                story_key=story_key,
                title=score.title,
                primary_raw_item_id=score.primary_raw_item_id,
                primary_topic_id=score.primary_topic_id,
                contour=score.contour,
                language=primary_feature.language,
                first_seen_at=format_utc(score.first_seen_at),
                last_seen_at=format_utc(score.last_seen_at),
                item_count=score.item_count,
                unique_item_count=score.unique_item_count,
                duplicate_count=score.duplicate_count,
                source_count=score.source_count,
                score=score.score,
                velocity=score.velocity,
                score_breakdown_json=score.breakdown_json,
                created_at=now_s,
                updated_at=now_s,
                members=members,
            )
        )

    occurrences = repo.load_topic_occurrences()
    metrics = compute_topic_metrics(
        taxonomy,
        occurrences,
        now=now,
        baseline_days=config.trend_baseline_days,
    )
    repo.replace_active_layer(
        stories=stories,
        topic_scores=metrics.scores,
        topic_daily=metrics.daily,
        meta={
            "taxonomy_version": taxonomy.version,
            "story_window_hours": config.story_window_hours,
            "last_run_at": now_s,
        },
        now=now,
    )
    return repo.load_summary(cutoff=cutoff)
