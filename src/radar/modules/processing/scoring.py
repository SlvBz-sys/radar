"""Deterministic story scoring and topic trend metrics (no LLM, no randomness)."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from radar.core.timeutil import format_utc

from .clustering import DocumentCluster
from .models import TopicDailyRecord, TopicScoreRecord
from .taxonomy import Taxonomy

MIN_RECENCY_SECONDS = 0.0


@dataclass(frozen=True, slots=True)
class StoryScore:
    score: float
    velocity: float
    breakdown_json: str
    primary_topic_id: str | None
    contour: str | None
    primary_raw_item_id: int
    title: str
    first_seen_at: datetime
    last_seen_at: datetime
    item_count: int
    unique_item_count: int
    duplicate_count: int
    source_count: int
    primary_member_index: int


@dataclass(frozen=True, slots=True)
class TopicMetrics:
    scores: tuple[TopicScoreRecord, ...]
    daily: tuple[TopicDailyRecord, ...]


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _mentions_between(
    times: list[datetime],
    start: datetime,
    end: datetime,
) -> int:
    return sum(1 for value in times if start <= value <= end)


def score_story(
    cluster: DocumentCluster,
    taxonomy: Taxonomy,
    *,
    now: datetime,
    score_half_life_hours: float,
) -> StoryScore:
    """Compute a transparent 0..100 story score and pick its canonical primary member."""
    pairs = list(zip(cluster.members, cluster.features, strict=True))
    features = [feature for _, feature in pairs]

    topic_totals: dict[str, float] = defaultdict(float)
    for member, feature in pairs:
        if member.is_duplicate:
            continue
        for topic_id, confidence in feature.topics.items():
            topic_totals[topic_id] += confidence
    if not topic_totals:
        for _, feature in pairs:
            for topic_id, confidence in feature.topics.items():
                topic_totals[topic_id] += confidence
    primary_topic_id: str | None = None
    contour: str | None = None
    if topic_totals:
        primary_topic_id = sorted(topic_totals.items(), key=lambda item: (-item[1], item[0]))[0][0]
        topic_def = taxonomy.topic_by_id.get(primary_topic_id)
        if topic_def is not None:
            contour = topic_def.contour

    primary_index = sorted(
        range(len(pairs)),
        key=lambda index: (
            -len(features[index].tokens),
            features[index].effective_at,
            features[index].raw_item_id,
        ),
    )[0]
    primary = features[primary_index]

    first_seen = min(feature.effective_at for feature in features)
    last_seen = max(feature.effective_at for feature in features)
    source_count = len({feature.source_id for feature in features})
    duplicate_count = sum(1 for member, _ in pairs if member.is_duplicate)
    item_count = len(pairs)
    unique_item_count = max(1, item_count - duplicate_count)

    start_24h = now - timedelta(hours=24)
    start_6h = now - timedelta(hours=6)
    times = [feature.effective_at for feature in features]
    mentions_24h = _mentions_between(times, start_24h, now)
    mentions_6h = _mentions_between(times, start_6h, now)

    age_hours = max(MIN_RECENCY_SECONDS, (now - last_seen).total_seconds() / 3600.0)
    source_component = min(1.0, math.log1p(source_count) / math.log1p(5))
    coverage_component = min(1.0, math.log1p(unique_item_count) / math.log1p(5))
    recency_component = math.exp(-age_hours / score_half_life_hours)
    burst_component = min(1.0, math.log1p(mentions_6h) / math.log1p(4))
    has_topic = bool(features[primary_index].topics)
    only_patch_topics = has_topic and all(
        topic_id in ("patches", "lifecycle-eol") for topic_id in features[primary_index].topics
    )
    relevance_component = (
        1.0 if has_topic and not only_patch_topics else (0.7 if has_topic else 0.4)
    )

    score_value = 100.0 * (
        0.30 * source_component
        + 0.20 * coverage_component
        + 0.25 * recency_component
        + 0.15 * burst_component
        + 0.10 * relevance_component
    )
    breakdown = {
        "sources": round(source_component, 4),
        "coverage": round(coverage_component, 4),
        "recency": round(recency_component, 4),
        "burst": round(burst_component, 4),
        "relevance": round(relevance_component, 4),
        "source_count": source_count,
        "item_count": item_count,
        "unique_item_count": unique_item_count,
        "duplicate_count": duplicate_count,
        "mentions_24h": mentions_24h,
        "mentions_6h": mentions_6h,
        "age_hours": round(age_hours, 3),
    }
    title = primary.title_clean.strip() or f"Item #{primary.raw_item_id}"
    return StoryScore(
        score=round(score_value, 2),
        velocity=round(mentions_24h / 24.0, 4),
        breakdown_json=json.dumps(
            breakdown, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ),
        primary_topic_id=primary_topic_id,
        contour=contour,
        primary_raw_item_id=primary.raw_item_id,
        title=title[:300],
        first_seen_at=first_seen,
        last_seen_at=last_seen,
        item_count=item_count,
        unique_item_count=unique_item_count,
        duplicate_count=duplicate_count,
        source_count=source_count,
        primary_member_index=primary_index,
    )


def compute_topic_metrics(
    taxonomy: Taxonomy,
    occurrences: list[tuple[str, datetime, str]],
    *,
    now: datetime,
    baseline_days: int,
) -> TopicMetrics:
    """Compute 24h/prev-24h topic metrics, baseline z-score and daily history."""
    start_24h = now - timedelta(hours=24)
    start_48h = now - timedelta(hours=48)

    daily_mentions: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    daily_sources: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    mentions_24h: dict[str, int] = defaultdict(int)
    mentions_prev_24h: dict[str, int] = defaultdict(int)
    sources_24h: dict[str, set[str]] = defaultdict(set)

    for topic_id, effective_at, source_id in occurrences:
        if topic_id not in taxonomy.topic_by_id:
            continue
        day = effective_at.astimezone(UTC).date().isoformat()
        daily_mentions[topic_id][day] += 1
        daily_sources[topic_id][day].add(source_id)
        if start_24h <= effective_at <= now:
            mentions_24h[topic_id] += 1
            sources_24h[topic_id].add(source_id)
        elif start_48h <= effective_at < start_24h:
            mentions_prev_24h[topic_id] += 1

    today = now.astimezone(UTC).date()
    baseline_day_keys = [
        (today - timedelta(days=offset)).isoformat() for offset in range(1, baseline_days + 1)
    ]

    scores: list[TopicScoreRecord] = []
    now_s = format_utc(now)
    for topic in taxonomy.topics:
        topic_id = topic.id
        current = mentions_24h.get(topic_id, 0)
        previous = mentions_prev_24h.get(topic_id, 0)
        baseline_values = [
            float(daily_mentions.get(topic_id, {}).get(day_key, 0)) for day_key in baseline_day_keys
        ]
        mean = sum(baseline_values) / len(baseline_values) if baseline_values else 0.0
        variance = (
            sum((value - mean) ** 2 for value in baseline_values) / len(baseline_values)
            if baseline_values
            else 0.0
        )
        std = math.sqrt(variance)
        denominator = max(1.0, math.sqrt(max(0.0, mean))) if std < 1e-9 else std
        zscore = _clamp((current - mean) / denominator, -10.0, 10.0)
        acceleration = (current - previous) / max(1, previous)
        z_component = _clamp((zscore + 1.0) / 4.0, 0.0, 1.0)
        accel_component = _clamp((acceleration + 1.0) / 2.0, 0.0, 1.0)
        volume_component = min(1.0, math.log1p(current) / math.log1p(10))
        trend_score = (
            0.0
            if current == 0
            else 100.0 * (0.5 * z_component + 0.3 * accel_component + 0.2 * volume_component)
        )
        scores.append(
            TopicScoreRecord(
                topic_id=topic_id,
                computed_at=now_s,
                mentions_24h=current,
                mentions_prev_24h=previous,
                distinct_sources_24h=len(sources_24h.get(topic_id, set())),
                baseline_mean=round(mean, 4),
                baseline_std=round(std, 4),
                zscore=round(zscore, 4),
                velocity=round(current / 24.0, 4),
                acceleration=round(acceleration, 4),
                trend_score=round(trend_score, 2),
            )
        )

    daily_rows: list[TopicDailyRecord] = []
    for topic_id in sorted(daily_mentions):
        for day in sorted(daily_mentions[topic_id]):
            daily_rows.append(
                TopicDailyRecord(
                    topic_id=topic_id,
                    day=day,
                    mentions=int(daily_mentions[topic_id][day]),
                    distinct_sources=len(daily_sources[topic_id][day]),
                )
            )
    return TopicMetrics(scores=tuple(scores), daily=tuple(daily_rows))
