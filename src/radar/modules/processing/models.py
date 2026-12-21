"""Typed data records shared by the processing pipeline and repository."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class RawItem:
    id: int
    source_id: str
    external_id: str
    url: str | None
    title: str | None
    summary: str | None
    author: str | None
    published_at: datetime | None
    first_seen_at: datetime
    revision: int
    raw_payload: str


@dataclass(frozen=True, slots=True)
class ExtractedTopic:
    topic_id: str
    confidence: float
    matched_terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ExtractedEntity:
    entity_key: str
    entity_type: str
    display_name: str
    confidence: float


@dataclass(frozen=True, slots=True)
class ExtractedVersion:
    product_key: str
    product_name: str
    version: str


@dataclass(frozen=True, slots=True)
class ExtractedDocument:
    raw_item_id: int
    source_id: str
    processed_revision: int
    processed_at: str
    effective_at: datetime
    published_at: datetime | None
    title_clean: str
    clean_text: str
    language: str
    canonical_url: str | None
    url_hash: str | None
    title_hash: str
    content_hash: str
    topics: tuple[ExtractedTopic, ...]
    entities: tuple[ExtractedEntity, ...]
    versions: tuple[ExtractedVersion, ...]


@dataclass(slots=True)
class StoredDocument:
    raw_item_id: int
    source_id: str
    processed_revision: int
    effective_at: datetime
    published_at: datetime | None
    title_clean: str
    clean_text: str
    language: str
    canonical_url: str | None
    url_hash: str | None
    title_hash: str
    content_hash: str
    topics: dict[str, float] = field(default_factory=dict)
    entities: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StoryMemberRecord:
    raw_item_id: int
    similarity: float
    is_primary: bool
    is_duplicate: bool
    added_at: str


@dataclass(frozen=True, slots=True)
class StoryRecord:
    id: int
    story_key: str
    title: str
    primary_raw_item_id: int
    primary_topic_id: str | None
    contour: str | None
    language: str
    first_seen_at: str
    last_seen_at: str
    item_count: int
    unique_item_count: int
    duplicate_count: int
    source_count: int
    score: float
    velocity: float
    score_breakdown_json: str
    created_at: str
    updated_at: str
    members: tuple[StoryMemberRecord, ...]


@dataclass(frozen=True, slots=True)
class TopicScoreRecord:
    topic_id: str
    computed_at: str
    mentions_24h: int
    mentions_prev_24h: int
    distinct_sources_24h: int
    baseline_mean: float
    baseline_std: float
    zscore: float
    velocity: float
    acceleration: float
    trend_score: float


@dataclass(frozen=True, slots=True)
class TopicDailyRecord:
    topic_id: str
    day: str
    mentions: int
    distinct_sources: int


@dataclass(frozen=True, slots=True)
class TopicSummary:
    topic_id: str
    label: str
    contour: str
    mentions_24h: int
    zscore: float
    acceleration: float
    trend_score: float


@dataclass(frozen=True, slots=True)
class StorySummary:
    story_id: int
    title: str
    score: float
    item_count: int
    source_count: int
    duplicate_count: int
    primary_topic_id: str | None


@dataclass(frozen=True, slots=True)
class ProcessingSummary:
    total_documents: int
    active_documents: int
    active_stories: int
    duplicate_items: int
    topics_tracked: int
    pending_documents: int
    stories: tuple[StorySummary, ...]
    topics: tuple[TopicSummary, ...]
