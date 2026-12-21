"""SQL repository for samari concepts, lessons and reactions."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from radar.core.db import Database
from radar.core.timeutil import format_utc, parse_utc

from .knowledge import KnowledgeMap
from .models import ConceptRow, LessonRecord, SamariSummary


def _json_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        return ()
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return ()
    if not isinstance(decoded, list):
        return ()
    return tuple(str(item) for item in decoded)


def _encode_ids(values: tuple[str, ...]) -> str:
    return json.dumps(list(values), ensure_ascii=False, separators=(",", ":"))


def _row_to_lesson(row: sqlite3.Row) -> LessonRecord:
    return LessonRecord(
        id=int(row["id"]),
        kind=str(row["kind"]),
        lesson_date=str(row["lesson_date"]),
        week_iso=str(row["week_iso"]),
        title=str(row["title"]),
        note_path=str(row["note_path"]),
        concept_ids=_json_list(row["concept_ids_json"]),
        model=str(row["model"]) if row["model"] is not None else None,
        cost_usd=float(row["cost_usd"]),
        created_at=parse_utc(str(row["created_at"])),
    )


class SamariRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    # ---------- concepts ----------

    def seed_concepts(self, knowledge: KnowledgeMap, *, now: datetime) -> int:
        now_s = format_utc(now)
        with self._db.write() as conn:
            for concept in knowledge.concepts:
                conn.execute(
                    "INSERT INTO mod_samari_concepts "
                    "(concept_id, domain, title, prereqs_json, difficulty, state, "
                    "needs_review, last_lesson_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 'unknown', 0, NULL, ?) "
                    "ON CONFLICT(concept_id) DO UPDATE SET "
                    "domain = excluded.domain, title = excluded.title, "
                    "prereqs_json = excluded.prereqs_json, difficulty = excluded.difficulty, "
                    "updated_at = excluded.updated_at",
                    (
                        concept.id,
                        concept.domain,
                        concept.title,
                        _encode_ids(concept.prereqs),
                        concept.difficulty,
                        now_s,
                    ),
                )
        return len(knowledge.concepts)

    def list_concepts(self) -> list[ConceptRow]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT concept_id, domain, title, prereqs_json, difficulty, state, "
                "needs_review, last_lesson_at FROM mod_samari_concepts "
                "ORDER BY concept_id"
            ).fetchall()
        return [
            ConceptRow(
                concept_id=str(row["concept_id"]),
                domain=str(row["domain"]),
                title=str(row["title"]),
                prereqs=_json_list(row["prereqs_json"]),
                difficulty=int(row["difficulty"]),
                state=str(row["state"]),
                needs_review=bool(row["needs_review"]),
                last_lesson_at=(
                    str(row["last_lesson_at"]) if row["last_lesson_at"] is not None else None
                ),
            )
            for row in rows
        ]

    def concept_counts(self) -> tuple[int, dict[str, int], int]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS n FROM mod_samari_concepts GROUP BY state"
            ).fetchall()
            review = conn.execute(
                "SELECT COUNT(*) AS n FROM mod_samari_concepts WHERE needs_review = 1"
            ).fetchone()
        counts = {str(row["state"]): int(row["n"]) for row in rows}
        total = sum(counts.values())
        return total, counts, int(review["n"]) if review is not None else 0

    # ---------- lessons ----------

    def get_lesson(self, kind: str, lesson_date: str) -> LessonRecord | None:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT * FROM mod_samari_lessons WHERE kind = ? AND lesson_date = ?",
                (kind, lesson_date),
            ).fetchone()
        return _row_to_lesson(row) if row is not None else None

    def get_lesson_by_note(self, note_path: str) -> LessonRecord | None:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT * FROM mod_samari_lessons WHERE note_path = ?", (note_path,)
            ).fetchone()
        return _row_to_lesson(row) if row is not None else None

    def record_lesson(
        self,
        *,
        kind: str,
        lesson_date: str,
        week_iso: str,
        title: str,
        note_path: str,
        concept_ids: tuple[str, ...],
        model: str | None,
        cost_usd: float,
        now: datetime,
    ) -> int:
        now_s = format_utc(now)
        with self._db.write() as conn:
            cursor = conn.execute(
                "INSERT INTO mod_samari_lessons "
                "(kind, lesson_date, week_iso, title, note_path, concept_ids_json, "
                "model, cost_usd, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    kind,
                    lesson_date,
                    week_iso,
                    title,
                    note_path,
                    _encode_ids(concept_ids),
                    model,
                    cost_usd,
                    now_s,
                ),
            )
            for concept_id in concept_ids:
                conn.execute(
                    "UPDATE mod_samari_concepts SET last_lesson_at = ?, updated_at = ? "
                    "WHERE concept_id = ? AND (last_lesson_at IS NULL OR last_lesson_at < ?)",
                    (lesson_date, now_s, concept_id, lesson_date),
                )
            return int(cursor.lastrowid or 0)

    def lessons_between(
        self, start_date: str, end_date: str, *, kinds: tuple[str, ...] = ("lesson",)
    ) -> list[LessonRecord]:
        placeholders = ",".join("?" for _ in kinds)
        with self._db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM mod_samari_lessons WHERE lesson_date >= ? AND lesson_date <= ? "
                f"AND kind IN ({placeholders}) ORDER BY lesson_date ASC, id ASC",
                (start_date, end_date, *kinds),
            ).fetchall()
        return [_row_to_lesson(row) for row in rows]

    def recent_lessons(self, *, limit: int = 20) -> list[LessonRecord]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM mod_samari_lessons ORDER BY lesson_date DESC, id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [_row_to_lesson(row) for row in rows]

    # ---------- reactions ----------

    def replace_note_reactions(
        self,
        *,
        note_path: str,
        reactions: set[str],
        concept_ids: tuple[str, ...],
        now: datetime,
    ) -> None:
        now_s = format_utc(now)
        encoded = _encode_ids(concept_ids)
        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_samari_reactions WHERE note_path = ?", (note_path,))
            for reaction in sorted(reactions):
                conn.execute(
                    "INSERT INTO mod_samari_reactions "
                    "(note_path, reaction, concept_ids_json, updated_at) VALUES (?, ?, ?, ?)",
                    (note_path, reaction, encoded, now_s),
                )

    def load_reactions(self) -> dict[str, set[str]]:
        with self._db.read() as conn:
            rows = conn.execute("SELECT note_path, reaction FROM mod_samari_reactions").fetchall()
        result: dict[str, set[str]] = {}
        for row in rows:
            result.setdefault(str(row["note_path"]), set()).add(str(row["reaction"]))
        return result

    def reaction_counts(self) -> dict[str, int]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT reaction, COUNT(*) AS n FROM mod_samari_reactions GROUP BY reaction"
            ).fetchall()
        return {str(row["reaction"]): int(row["n"]) for row in rows}

    def recompute_states(self, *, now: datetime) -> None:
        """Derive concept states from latest checkbox reactions on daily lessons."""
        now_s = format_utc(now)
        with self._db.read() as conn:
            lessons = conn.execute(
                "SELECT * FROM mod_samari_lessons WHERE kind = 'lesson' "
                "ORDER BY lesson_date ASC, id ASC"
            ).fetchall()
            concepts = conn.execute("SELECT concept_id FROM mod_samari_concepts").fetchall()
            reaction_rows = conn.execute(
                "SELECT note_path, reaction FROM mod_samari_reactions"
            ).fetchall()
        reactions: dict[str, set[str]] = {}
        for row in reaction_rows:
            reactions.setdefault(str(row["note_path"]), set()).add(str(row["reaction"]))
        states: dict[str, tuple[str, bool]] = {
            str(row["concept_id"]): ("unknown", False) for row in concepts
        }
        for lesson in lessons:
            lesson_record = _row_to_lesson(lesson)
            tags = reactions.get(lesson_record.note_path, set())
            if not tags:
                continue
            for concept_id in lesson_record.concept_ids:
                if concept_id not in states:
                    continue
                state, review = states[concept_id]
                if "knew" in tags or "easy" in tags:
                    states[concept_id] = ("known", False)
                elif "hard" in tags:
                    states[concept_id] = ("read", True)
                elif "new" in tags and state != "known":
                    states[concept_id] = ("read", review)
        with self._db.write() as conn:
            for concept_id, (state, review) in states.items():
                conn.execute(
                    "UPDATE mod_samari_concepts SET state = ?, needs_review = ?, "
                    "updated_at = ? WHERE concept_id = ?",
                    (state, 1 if review else 0, now_s, concept_id),
                )

    # ---------- summary ----------

    def load_summary(self, *, limit: int = 20) -> SamariSummary:
        total, states, review = self.concept_counts()
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) AS n FROM mod_samari_lessons GROUP BY kind"
            ).fetchall()
        kinds = {str(row["kind"]): int(row["n"]) for row in rows}
        return SamariSummary(
            concepts_total=total,
            states=states,
            needs_review=review,
            lessons_total=sum(kinds.values()),
            lessons_by_kind=kinds,
            recent_lessons=tuple(self.recent_lessons(limit=limit)),
        )
