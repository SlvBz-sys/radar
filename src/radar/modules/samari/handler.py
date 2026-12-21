"""Job handlers for samari: lesson, lab, weekly review and reaction scan."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from radar.core.contracts import JobContext
from radar.core.errors import ConflictError, RetryableJobError
from radar.core.timeutil import format_utc
from radar.core.vault.paths import slugify

from .config import SamariConfig
from .generator import (
    SamariGenerationError,
    SamariUnavailableError,
    escape_md,
    generate_lab,
    generate_lesson,
    source_views,
)
from .knowledge import KnowledgeMap
from .models import ConceptRow, LabContent, LessonContent, SourceItem
from .reactions import parse_reactions
from .repository import SamariRepo
from .selector import select_next, select_week_concepts

STATUS_NOTE_PATH = "_machine/samari.md"
DAILY_NOTE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-.+\.md$")

REACTION_VIEW = (
    ("knew", "🟢", "уже знаю"),
    ("new", "🆕", "новое"),
    ("hard", "🔥", "сложно"),
    ("easy", "🙂", "легко"),
)


class SamariLessonPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SamariLabPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SamariReviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SamariScanPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _week_iso(day: date) -> str:
    iso = day.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _week_bounds(day: date) -> tuple[date, date]:
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def _read_minutes(content: LessonContent) -> int:
    words = sum(
        len(part.split())
        for part in (
            content.why,
            content.essence,
            content.mental_model,
            content.commands,
            content.mistakes,
            content.practice,
            content.connections,
        )
    )
    return max(5, min(15, round(words / 120)))


def _note_error(errors: list[str], message: str) -> None:
    errors.append(message[:500])


async def _write_housekeeping(
    ctx: JobContext,
    repo: SamariRepo,
    knowledge: KnowledgeMap,
    config: SamariConfig,
    *,
    now: datetime,
    errors: list[str] | tuple[str, ...] = (),
) -> None:
    if not config.status_note:
        return
    summary = repo.load_summary(limit=20)
    reactions = repo.reaction_counts()
    concepts = repo.list_concepts()
    by_domain: dict[str, dict[str, int]] = {
        domain_id: {"unknown": 0, "read": 0, "known": 0, "total": 0}
        for domain_id in knowledge.domains
    }
    for concept in concepts:
        bucket = by_domain.get(concept.domain)
        if bucket is None:
            continue
        bucket[concept.state] = bucket.get(concept.state, 0) + 1
        bucket["total"] += 1
    domains = [
        {"id": domain_id, "title": title, **by_domain[domain_id]}
        for domain_id, title in knowledge.domains.items()
    ]
    local_day = now.astimezone(ZoneInfo(config.timezone)).date()
    next_rows = select_next(
        concepts,
        repo.recent_lessons(limit=200),
        today=local_day + timedelta(days=1),
        limit=3,
    )
    next_concepts = [row.title for row in next_rows]
    errors_list = list(errors)
    ctx.vault.write_machine_file(
        owner="module:samari",
        path=f"{config.lessons_dir}/index.md",
        template="samari:index.md.j2",
        context={
            "summary": summary,
            "domains": domains,
            "next_concepts": next_concepts,
        },
        frontmatter={
            "type": "radar-samari-index",
            "generator": "samari",
            "owner": "module:samari",
            "generated_at": format_utc(now),
        },
    )
    ctx.vault.write_machine_file(
        owner="module:samari",
        path=STATUS_NOTE_PATH,
        template="samari:status.md.j2",
        context={
            "generated_at": now,
            "summary": summary,
            "reactions": reactions,
            "next_concepts": next_concepts,
            "errors": errors_list,
            "lesson_cron": config.lesson_cron,
            "lab_cron": config.lab_cron,
            "review_cron": config.review_cron,
        },
        frontmatter={
            "type": "radar-samari-status",
            "generator": "samari",
            "owner": "module:samari",
            "generated_at": format_utc(now),
        },
    )


async def _write_lesson_note(
    ctx: JobContext,
    *,
    concept: ConceptRow,
    domain_title: str,
    content: LessonContent,
    sources: list[SourceItem],
    warnings: list[str],
    config: SamariConfig,
    local_day: date,
    now: datetime,
) -> str:
    slug = slugify(content.title, max_length=60)
    read_minutes = _read_minutes(content)
    context = {
        "content": content,
        "concept": concept,
        "domain_title": domain_title,
        "read_minutes": read_minutes,
        "sources": source_views(sources),
        "warnings": warnings,
    }
    frontmatter: dict[str, Any] = {
        "type": "linux-summary",
        "generator": "samari",
        "owner": "module:samari",
        "date": local_day.isoformat(),
        "read_minutes": read_minutes,
        "difficulty": concept.difficulty,
        "concepts": [concept.concept_id],
        "sources": len(sources),
    }
    for attempt in range(1, 11):
        suffix = "" if attempt == 1 else f"-{attempt}"
        path = f"{config.lessons_dir}/{local_day.isoformat()}-{slug}{suffix}.md"
        try:
            ctx.vault.create_note(
                owner="module:samari",
                path=path,
                template="samari:lesson.md.j2",
                context=context,
                frontmatter=frontmatter,
            )
            return path
        except ConflictError:
            continue
    path = f"{config.lessons_dir}/{local_day.isoformat()}-{slug}-{int(now.timestamp())}.md"
    ctx.vault.create_note(
        owner="module:samari",
        path=path,
        template="samari:lesson.md.j2",
        context=context,
        frontmatter=frontmatter,
    )
    return path


async def handle_samari_lesson(
    ctx: JobContext,
    payload: Any,
    *,
    config: SamariConfig,
    knowledge: KnowledgeMap,
) -> None:
    del payload
    now = ctx.clock.now()
    repo = SamariRepo(ctx.db)
    local_day = now.astimezone(ZoneInfo(config.timezone)).date()
    week_iso = _week_iso(local_day)
    ctx.set_progress(percent=5, message="samari: seeding knowledge map")
    await asyncio.to_thread(repo.seed_concepts, knowledge, now=now)
    if repo.get_lesson("lesson", local_day.isoformat()) is not None:
        ctx.log.info("samari lesson for %s already exists; skipping", local_day.isoformat())
        ctx.set_progress(percent=100, message="samari lesson already exists")
        return

    concepts = await asyncio.to_thread(repo.list_concepts)
    lessons = await asyncio.to_thread(repo.recent_lessons, limit=200)
    selected = select_next(concepts, lessons, today=local_day, limit=1)
    if not selected:
        ctx.log.warning(
            "samari has no frontier concepts available",
            extra={"event": "samari_no_frontier"},
        )
        await _write_housekeeping(
            ctx, repo, knowledge, config, now=now, errors=["no frontier concepts available"]
        )
        ctx.set_progress(percent=100, message="samari: no frontier concepts")
        return
    concept = selected[0]
    domain_title = knowledge.domains.get(concept.domain, concept.domain)
    prereq_titles = [
        knowledge.by_id[prereq].title for prereq in concept.prereqs if prereq in knowledge.by_id
    ]
    ctx.set_progress(percent=20, message=f"samari: generating lesson for {concept.concept_id}")
    errors: list[str] = []
    try:
        content, sources, warnings, model, cost = await generate_lesson(
            ctx.db,
            concept,
            prereq_titles=prereq_titles,
            config=config,
            now=now,
        )
    except SamariUnavailableError as exc:
        _note_error(errors, str(exc))
        ctx.log.warning(
            "samari lesson unavailable: %s",
            exc,
            extra={"event": "samari_unavailable", "concept_id": concept.concept_id},
        )
        await _write_housekeeping(ctx, repo, knowledge, config, now=now, errors=errors)
        ctx.set_progress(percent=100, message="samari lesson skipped")
        return
    except SamariGenerationError as exc:
        _note_error(errors, str(exc))
        await _write_housekeeping(ctx, repo, knowledge, config, now=now, errors=errors)
        raise RetryableJobError(str(exc)) from exc

    ctx.set_progress(percent=80, message="samari: writing lesson note")
    note_path = await _write_lesson_note(
        ctx,
        concept=concept,
        domain_title=domain_title,
        content=content,
        sources=sources,
        warnings=warnings,
        config=config,
        local_day=local_day,
        now=now,
    )
    await asyncio.to_thread(
        repo.record_lesson,
        kind="lesson",
        lesson_date=local_day.isoformat(),
        week_iso=week_iso,
        title=content.title,
        note_path=note_path,
        concept_ids=(concept.concept_id,),
        model=model,
        cost_usd=cost,
        now=now,
    )
    await _write_housekeeping(ctx, repo, knowledge, config, now=now, errors=errors)
    ctx.log.info(
        "samari lesson created: %s (%s, cost~%.4f)",
        note_path,
        concept.concept_id,
        cost,
        extra={
            "event": "samari_lesson_created",
            "concept_id": concept.concept_id,
            "samari_path": note_path,
        },
    )
    ctx.set_progress(percent=100, message="samari lesson complete")


def _lab_note_path(config: SamariConfig, week_iso: str) -> str:
    return f"{config.lessons_dir}/lab-{week_iso}.md"


async def _write_lab_note(
    ctx: JobContext,
    *,
    config: SamariConfig,
    week_iso: str,
    content: LabContent,
    concept_ids: tuple[str, ...],
    sources: list[SourceItem],
    warnings: list[str],
    local_day: date,
) -> str:
    path = _lab_note_path(config, week_iso)
    ctx.vault.create_note(
        owner="module:samari",
        path=path,
        template="samari:lab.md.j2",
        context={
            "content": content,
            "week_label": week_iso,
            "sources": source_views(sources),
            "warnings": warnings,
        },
        frontmatter={
            "type": "linux-lab",
            "generator": "samari",
            "owner": "module:samari",
            "week": week_iso,
            "date": local_day.isoformat(),
            "concepts": list(concept_ids),
        },
    )
    return path


async def handle_samari_lab(
    ctx: JobContext,
    payload: Any,
    *,
    config: SamariConfig,
    knowledge: KnowledgeMap,
) -> None:
    del payload
    now = ctx.clock.now()
    repo = SamariRepo(ctx.db)
    local_day = now.astimezone(ZoneInfo(config.timezone)).date()
    week_iso = _week_iso(local_day)
    ctx.set_progress(percent=5, message="samari: preparing lab")
    await asyncio.to_thread(repo.seed_concepts, knowledge, now=now)
    path = _lab_note_path(config, week_iso)
    if (
        repo.get_lesson("lab", local_day.isoformat()) is not None
        or (ctx.config.vault_root / path).exists()
    ):
        ctx.log.info("samari lab for %s already exists; skipping", week_iso)
        ctx.set_progress(percent=100, message="samari lab already exists")
        return
    monday, sunday = _week_bounds(local_day)
    concepts = await asyncio.to_thread(repo.list_concepts)
    lessons_week = await asyncio.to_thread(
        repo.lessons_between, monday.isoformat(), sunday.isoformat(), kinds=("lesson",)
    )
    week_concepts = select_week_concepts(concepts, lessons_week, week_start=monday, week_end=sunday)
    if not week_concepts:
        week_concepts = select_next(
            concepts,
            await asyncio.to_thread(repo.recent_lessons, limit=200),
            today=local_day,
            limit=2,
        )
    if not week_concepts:
        ctx.log.warning("samari lab has no concepts", extra={"event": "samari_no_frontier"})
        await _write_housekeeping(
            ctx, repo, knowledge, config, now=now, errors=["no concepts for lab"]
        )
        ctx.set_progress(percent=100, message="samari lab skipped")
        return
    ctx.set_progress(percent=25, message="samari: generating lab")
    errors: list[str] = []
    try:
        content, sources, warnings, model, cost = await generate_lab(
            ctx.db, week_concepts, config=config, now=now
        )
    except SamariUnavailableError as exc:
        _note_error(errors, str(exc))
        ctx.log.warning(
            "samari lab unavailable: %s",
            exc,
            extra={"event": "samari_unavailable"},
        )
        await _write_housekeeping(ctx, repo, knowledge, config, now=now, errors=errors)
        ctx.set_progress(percent=100, message="samari lab skipped")
        return
    except SamariGenerationError as exc:
        _note_error(errors, str(exc))
        await _write_housekeeping(ctx, repo, knowledge, config, now=now, errors=errors)
        raise RetryableJobError(str(exc)) from exc

    ctx.set_progress(percent=80, message="samari: writing lab note")
    concept_ids = tuple(concept.concept_id for concept in week_concepts)
    note_path = await _write_lab_note(
        ctx,
        config=config,
        week_iso=week_iso,
        content=content,
        concept_ids=concept_ids,
        sources=sources,
        warnings=warnings,
        local_day=local_day,
    )
    await asyncio.to_thread(
        repo.record_lesson,
        kind="lab",
        lesson_date=local_day.isoformat(),
        week_iso=week_iso,
        title=content.title,
        note_path=note_path,
        concept_ids=concept_ids,
        model=model,
        cost_usd=cost,
        now=now,
    )
    await _write_housekeeping(ctx, repo, knowledge, config, now=now, errors=errors)
    ctx.log.info(
        "samari lab created: %s (concepts=%d, cost~%.4f)",
        note_path,
        len(week_concepts),
        cost,
        extra={"event": "samari_lab_created", "samari_path": note_path},
    )
    ctx.set_progress(percent=100, message="samari lab complete")


def _wikilink(note_path: str, title: str) -> str:
    target = note_path.removesuffix(".md")
    return f"[[{target}|{escape_md(title)}]]"


async def handle_samari_review(
    ctx: JobContext,
    payload: Any,
    *,
    config: SamariConfig,
    knowledge: KnowledgeMap,
) -> None:
    del payload
    now = ctx.clock.now()
    repo = SamariRepo(ctx.db)
    local_day = now.astimezone(ZoneInfo(config.timezone)).date()
    week_iso = _week_iso(local_day)
    ctx.set_progress(percent=5, message="samari: preparing weekly review")
    await asyncio.to_thread(repo.seed_concepts, knowledge, now=now)
    path = f"{config.lessons_dir}/week-{week_iso}.md"
    if (
        repo.get_lesson("review", local_day.isoformat()) is not None
        or (ctx.config.vault_root / path).exists()
    ):
        ctx.log.info("samari review for %s already exists; skipping", week_iso)
        ctx.set_progress(percent=100, message="samari review already exists")
        return
    monday, sunday = _week_bounds(local_day)
    concepts = await asyncio.to_thread(repo.list_concepts)
    lessons_week = await asyncio.to_thread(
        repo.lessons_between, monday.isoformat(), sunday.isoformat(), kinds=("lesson",)
    )
    week_concepts = select_week_concepts(concepts, lessons_week, week_start=monday, week_end=sunday)
    reactions_by_note = await asyncio.to_thread(repo.load_reactions)
    counts = {"knew": 0, "new": 0, "hard": 0, "easy": 0}
    for lesson in lessons_week:
        for tag in reactions_by_note.get(lesson.note_path, set()):
            if tag in counts:
                counts[tag] += 1
    reactions_view = [
        {"icon": icon, "label": label, "count": counts[key]}
        for key, icon, label in REACTION_VIEW
        if counts.get(key, 0) > 0
    ]
    learned = [row.title for row in week_concepts if row.state == "known"]
    review = [row.title for row in week_concepts if row.needs_review]
    next_rows = select_next(
        concepts,
        await asyncio.to_thread(repo.recent_lessons, limit=200),
        today=local_day + timedelta(days=1),
        limit=3,
    )
    views = [
        {
            "link_md": _wikilink(lesson.note_path, lesson.title),
            "meta": lesson.lesson_date,
        }
        for lesson in lessons_week
    ]
    title = f"Итоги недели {week_iso}"
    ctx.vault.create_note(
        owner="module:samari",
        path=path,
        template="samari:week.md.j2",
        context={
            "week_label": week_iso,
            "date_range": f"{monday.isoformat()} — {sunday.isoformat()}",
            "lessons": views,
            "reactions": reactions_view,
            "learned": learned,
            "review": review,
            "next_concepts": [row.title for row in next_rows],
        },
        frontmatter={
            "type": "linux-week",
            "generator": "samari",
            "owner": "module:samari",
            "week": week_iso,
            "date": local_day.isoformat(),
        },
    )
    await asyncio.to_thread(
        repo.record_lesson,
        kind="review",
        lesson_date=local_day.isoformat(),
        week_iso=week_iso,
        title=title,
        note_path=path,
        concept_ids=(),
        model=None,
        cost_usd=0.0,
        now=now,
    )
    await _write_housekeeping(ctx, repo, knowledge, config, now=now)
    ctx.log.info(
        "samari weekly review created: %s",
        path,
        extra={"event": "samari_review_created", "samari_path": path},
    )
    ctx.set_progress(percent=100, message="samari review complete")


async def handle_samari_scan(
    ctx: JobContext,
    payload: Any,
    *,
    config: SamariConfig,
    knowledge: KnowledgeMap,
) -> None:
    del payload
    now = ctx.clock.now()
    repo = SamariRepo(ctx.db)
    ctx.set_progress(percent=10, message="samari: seeding and scanning reactions")
    await asyncio.to_thread(repo.seed_concepts, knowledge, now=now)
    directory = ctx.config.vault_root / config.lessons_dir
    errors: list[str] = []
    scanned = 0
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            if not path.is_file() or DAILY_NOTE_RE.fullmatch(path.name) is None:
                continue
            rel = f"{config.lessons_dir}/{path.name}"
            lesson = repo.get_lesson_by_note(rel)
            if lesson is None:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"{rel}: {exc}")
                continue
            reactions = parse_reactions(text)
            await asyncio.to_thread(
                repo.replace_note_reactions,
                note_path=rel,
                reactions=reactions,
                concept_ids=lesson.concept_ids,
                now=now,
            )
            scanned += 1
    await asyncio.to_thread(repo.recompute_states, now=now)
    await _write_housekeeping(ctx, repo, knowledge, config, now=now, errors=errors)
    counts = repo.reaction_counts()
    ctx.log.info(
        "samari scan complete: notes=%d reactions=%s",
        scanned,
        counts,
        extra={"event": "samari_scanned", "samari_notes": scanned},
    )
    ctx.set_progress(percent=100, message="samari scan complete")
