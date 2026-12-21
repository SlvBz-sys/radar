"""Typed records for the samari learning module."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class ConceptRow:
    concept_id: str
    domain: str
    title: str
    prereqs: tuple[str, ...]
    difficulty: int
    state: str
    needs_review: bool
    last_lesson_at: str | None


@dataclass(frozen=True, slots=True)
class LessonRecord:
    id: int
    kind: str
    lesson_date: str
    week_iso: str
    title: str
    note_path: str
    concept_ids: tuple[str, ...]
    model: str | None
    cost_usd: float
    created_at: datetime


@dataclass(frozen=True, slots=True)
class SourceItem:
    title: str
    url: str | None
    source: str
    excerpt: str


@dataclass(frozen=True, slots=True)
class QuizItem:
    question: str
    answer: str


@dataclass(frozen=True, slots=True)
class LessonContent:
    title: str
    why: str
    essence: str
    mental_model: str
    commands: str
    mistakes: str
    quiz: tuple[QuizItem, ...]
    practice: str
    connections: str
    sources_note: str = ""


@dataclass(frozen=True, slots=True)
class LabStep:
    title: str
    commands: str
    expected: str
    troubleshooting: str


@dataclass(frozen=True, slots=True)
class LabContent:
    title: str
    goal: str
    prereqs: tuple[str, ...]
    steps: tuple[LabStep, ...]
    final_checks: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SamariSummary:
    concepts_total: int
    states: dict[str, int]
    needs_review: int
    lessons_total: int
    lessons_by_kind: dict[str, int]
    recent_lessons: tuple[LessonRecord, ...]
