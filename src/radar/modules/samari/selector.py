"""Deterministic selection of the next concept(s) for samari."""

from __future__ import annotations

from datetime import date, timedelta

from .models import ConceptRow, LessonRecord

RECENT_LESSON_DAYS = 5
REVIEW_COOLDOWN_DAYS = 2
DOMAIN_BALANCE_DAYS = 7


def _satisfied_prereqs(
    concept: ConceptRow,
    by_id: dict[str, ConceptRow],
) -> bool:
    for prereq in concept.prereqs:
        row = by_id.get(prereq)
        if row is None or row.state not in ("read", "known"):
            return False
    return True


def select_next(
    concepts: list[ConceptRow],
    lessons: list[LessonRecord],
    *,
    today: date,
    limit: int = 1,
) -> list[ConceptRow]:
    """Pick frontier concepts, preferring weak spots and least-covered domains."""
    if limit <= 0 or not concepts:
        return []
    by_id = {concept.concept_id: concept for concept in concepts}
    recent_cutoff = (today - timedelta(days=RECENT_LESSON_DAYS)).isoformat()
    balance_cutoff = (today - timedelta(days=DOMAIN_BALANCE_DAYS)).isoformat()
    cooldown_cutoff = (today - timedelta(days=REVIEW_COOLDOWN_DAYS)).isoformat()

    recent_ids: set[str] = set()
    domain_counts: dict[str, int] = {}
    for lesson in lessons:
        if lesson.kind != "lesson":
            continue
        if lesson.lesson_date >= recent_cutoff:
            recent_ids.update(lesson.concept_ids)
        if lesson.lesson_date >= balance_cutoff:
            for concept_id in lesson.concept_ids:
                row = by_id.get(concept_id)
                if row is not None:
                    domain_counts[row.domain] = domain_counts.get(row.domain, 0) + 1

    candidates: list[tuple[int, int, int, int, str, ConceptRow]] = []
    for position, concept in enumerate(concepts):
        if concept.state == "known":
            continue
        if not _satisfied_prereqs(concept, by_id):
            continue
        if concept.concept_id in recent_ids:
            can_review = (
                concept.needs_review
                and concept.last_lesson_at is not None
                and concept.last_lesson_at <= cooldown_cutoff
            )
            if not can_review:
                continue
        review_rank = 0 if concept.needs_review else 1
        candidates.append(
            (
                review_rank,
                domain_counts.get(concept.domain, 0),
                concept.difficulty,
                position,
                concept.concept_id,
                concept,
            )
        )
    candidates.sort(key=lambda item: item[:5])
    return [item[5] for item in candidates[:limit]]


def select_week_concepts(
    concepts: list[ConceptRow],
    lessons: list[LessonRecord],
    *,
    week_start: date,
    week_end: date,
) -> list[ConceptRow]:
    """Concepts covered by daily lessons of the given ISO week (deduplicated)."""
    by_id = {concept.concept_id: concept for concept in concepts}
    selected: list[ConceptRow] = []
    seen: set[str] = set()
    for lesson in lessons:
        if lesson.kind != "lesson":
            continue
        if lesson.lesson_date < week_start.isoformat() or lesson.lesson_date > week_end.isoformat():
            continue
        for concept_id in lesson.concept_ids:
            if concept_id in seen or concept_id not in by_id:
                continue
            seen.add(concept_id)
            selected.append(by_id[concept_id])
    return selected
