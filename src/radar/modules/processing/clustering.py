"""Deterministic deduplication and story clustering for active-window documents."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from .models import StoredDocument
from .text import (
    body_shingles,
    mixed_similarity,
    title_shingles,
    tokenize,
)


@dataclass(slots=True)
class DocFeatures:
    raw_item_id: int
    source_id: str
    language: str
    effective_at: datetime
    title_clean: str
    title_tokens: tuple[str, ...]
    tokens: tuple[str, ...]
    title_shingles: frozenset[str]
    body_shingles: frozenset[str]
    url_hash: str | None
    title_hash: str
    content_hash: str
    topics: dict[str, float]
    entities: frozenset[str]
    token_counts: dict[str, float] = field(default_factory=dict)
    vector: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ClusterMember:
    raw_item_id: int
    similarity: float
    is_duplicate: bool


@dataclass(frozen=True, slots=True)
class DocumentCluster:
    id: int
    language: str
    members: tuple[ClusterMember, ...]
    features: tuple[DocFeatures, ...]


@dataclass(slots=True)
class _StoryState:
    id: int
    language: str
    members: list[DocFeatures]
    links: list[tuple[int, float, bool]]
    sum_vector: dict[str, float]


def _build_features(
    document: StoredDocument,
    stopwords: frozenset[str],
) -> DocFeatures:
    title_tokens = tokenize(document.title_clean, stopwords)
    body_tokens = tokenize(document.clean_text, stopwords)
    # Very short bodies are usually boilerplate ("Comments", "Read more", ...), so they do not
    # participate in Jaccard/TF-IDF clustering; the title carries the story signal.
    substantial_body = body_tokens if len(body_tokens) >= 5 else ()
    all_tokens = title_tokens + substantial_body
    counts = Counter(all_tokens)
    token_counts = {token: float(count) for token, count in counts.items()}
    return DocFeatures(
        raw_item_id=document.raw_item_id,
        source_id=document.source_id,
        language=document.language,
        effective_at=document.effective_at,
        title_clean=document.title_clean,
        title_tokens=title_tokens,
        tokens=all_tokens,
        title_shingles=title_shingles(title_tokens),
        body_shingles=body_shingles(substantial_body),
        url_hash=document.url_hash,
        title_hash=document.title_hash,
        content_hash=document.content_hash,
        topics=dict(document.topics),
        entities=frozenset(document.entities),
        token_counts=token_counts,
    )


def _compute_idf(features: list[DocFeatures]) -> dict[str, float]:
    total = len(features)
    document_frequency: Counter[str] = Counter()
    for feature in features:
        for token in feature.token_counts:
            document_frequency[token] += 1
    return {
        token: math.log((1.0 + total) / (1.0 + df)) + 1.0
        for token, df in document_frequency.items()
    }


def _compute_vectors(features: list[DocFeatures], idf: dict[str, float]) -> None:
    for feature in features:
        if not feature.token_counts:
            feature.vector = {}
            continue
        total = sum(feature.token_counts.values())
        raw: dict[str, float] = {}
        for token, count in feature.token_counts.items():
            tf = 1.0 + math.log(count) if count > 0 else 0.0
            raw[token] = (tf / total) * idf.get(token, 1.0)
        norm = math.sqrt(sum(value * value for value in raw.values()))
        if norm <= 0:
            feature.vector = {}
        else:
            feature.vector = {token: value / norm for token, value in raw.items()}


def _cosine(document_vector: dict[str, float], story_sum: dict[str, float]) -> float:
    if not document_vector or not story_sum:
        return 0.0
    dot = sum(weight * story_sum.get(token, 0.0) for token, weight in document_vector.items())
    if dot <= 0:
        return 0.0
    norm = math.sqrt(sum(value * value for value in story_sum.values()))
    if norm <= 0:
        return 0.0
    return dot / norm


def _similarity(left: DocFeatures, right: DocFeatures) -> float:
    return mixed_similarity(
        left_title=left.title_shingles,
        left_body=left.body_shingles,
        right_title=right.title_shingles,
        right_body=right.body_shingles,
    )


def _language_compatible(left: str, right: str) -> bool:
    return left == right or left == "unknown" or right == "unknown"


def _hash_keys(feature: DocFeatures) -> tuple[tuple[str, str], ...]:
    keys: list[tuple[str, str]] = [("content", feature.content_hash)]
    if feature.url_hash:
        keys.append(("url", feature.url_hash))
    if len(feature.title_tokens) >= 3:
        keys.append(("title", feature.title_hash))
    return tuple(keys)


def _add_to_story(
    story: _StoryState,
    feature: DocFeatures,
    *,
    similarity: float,
    is_duplicate: bool,
    token_index: dict[str, set[int]],
    entity_index: dict[str, set[int]],
    hash_index: dict[tuple[str, str], int],
) -> None:
    story.members.append(feature)
    story.links.append((feature.raw_item_id, similarity, is_duplicate))
    for token, weight in feature.vector.items():
        story.sum_vector[token] = story.sum_vector.get(token, 0.0) + weight
    for token in feature.vector:
        token_index.setdefault(token, set()).add(story.id)
    for entity in feature.entities:
        entity_index.setdefault(entity, set()).add(story.id)
    for key in _hash_keys(feature):
        hash_index.setdefault(key, story.id)


def cluster_documents(
    documents: Iterable[StoredDocument],
    *,
    stopwords: frozenset[str],
    story_threshold: float,
    duplicate_threshold: float,
) -> list[DocumentCluster]:
    """Cluster active-window documents into deterministic story groups.

    Documents are processed chronologically (effective time, raw item id). Exact content/URL/title
    duplicates join the existing story immediately. Other documents attach to the most similar
    story when the combined title/body Jaccard or TF-IDF centroid cosine reaches story_threshold.
    """
    ordered = sorted(documents, key=lambda item: (item.effective_at, item.raw_item_id))
    features = [_build_features(document, stopwords) for document in ordered]
    idf = _compute_idf(features)
    _compute_vectors(features, idf)

    stories: dict[int, _StoryState] = {}
    token_index: dict[str, set[int]] = {}
    entity_index: dict[str, set[int]] = {}
    hash_index: dict[tuple[str, str], int] = {}
    next_id = 1

    for feature in features:
        exact_id: int | None = None
        for key in _hash_keys(feature):
            existing = hash_index.get(key)
            if existing is not None:
                exact_id = existing
                break

        if exact_id is not None:
            _add_to_story(
                stories[exact_id],
                feature,
                similarity=1.0,
                is_duplicate=True,
                token_index=token_index,
                entity_index=entity_index,
                hash_index=hash_index,
            )
            continue

        candidates: set[int] = set()
        for token in feature.vector:
            candidates.update(token_index.get(token, ()))
        for entity in feature.entities:
            candidates.update(entity_index.get(entity, ()))

        best_id: int | None = None
        best_score = 0.0
        best_jaccard = 0.0
        for story_id in sorted(candidates):
            story = stories[story_id]
            if not _language_compatible(feature.language, story.language):
                continue
            centroid = _cosine(feature.vector, story.sum_vector)
            max_jaccard = 0.0
            for member in story.members:
                value = _similarity(feature, member)
                if value > max_jaccard:
                    max_jaccard = value
            score = max(centroid, max_jaccard)
            if score > best_score:
                best_score = score
                best_id = story_id
                best_jaccard = max_jaccard

        if best_id is not None and best_score >= story_threshold:
            is_duplicate = best_jaccard >= duplicate_threshold
            _add_to_story(
                stories[best_id],
                feature,
                similarity=round(min(1.0, best_score), 4),
                is_duplicate=is_duplicate,
                token_index=token_index,
                entity_index=entity_index,
                hash_index=hash_index,
            )
            continue

        story = _StoryState(
            id=next_id,
            language=feature.language,
            members=[],
            links=[],
            sum_vector={},
        )
        next_id += 1
        stories[story.id] = story
        _add_to_story(
            story,
            feature,
            similarity=1.0,
            is_duplicate=False,
            token_index=token_index,
            entity_index=entity_index,
            hash_index=hash_index,
        )

    clusters: list[DocumentCluster] = []
    for story_id in sorted(stories):
        story = stories[story_id]
        member_by_id = {member.raw_item_id: member for member in story.members}
        clusters.append(
            DocumentCluster(
                id=story.id,
                language=story.language,
                members=tuple(
                    ClusterMember(
                        raw_item_id=raw_id,
                        similarity=round(min(1.0, similarity), 4),
                        is_duplicate=duplicate,
                    )
                    for raw_id, similarity, duplicate in story.links
                ),
                features=tuple(member_by_id[link[0]] for link in story.links),
            )
        )
    return clusters
