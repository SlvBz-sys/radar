"""Typed records for feedback reactions and weights."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BriefItemLog:
    note_path: str
    section: str
    story_key: str
    story_id: int
    title: str
    url: str | None
    source_id: str
    topic_id: str | None
    contour: str | None


@dataclass(frozen=True, slots=True)
class DetectedReaction:
    note_path: str
    item_ref: str
    tag: str
    kind: str
    story_key: str | None
    story_id: int | None
    title: str
    url: str | None
    source_id: str | None
    topic_id: str | None
    contour: str | None


@dataclass(frozen=True, slots=True)
class FeedbackSummary:
    notes_scanned: int
    reactions_total: int
    up_total: int
    noise_total: int
    follow_total: int
    topics_tracked: int
    sources_tracked: int
    top_topics: tuple[tuple[str, float, int, int, int], ...]
    top_sources: tuple[tuple[str, float, int, int, int], ...]
    note_errors: tuple[str, ...]
