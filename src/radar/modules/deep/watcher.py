"""Watcher for !deep commands in inbox.md and #deep/checkbox requests on brief notes."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from pydantic import BaseModel, ConfigDict

from radar.core.contracts import JobContext
from radar.core.repositories.jobs import JobsRepo

from .config import DeepConfig
from .repository import DeepRepo
from .status import write_deep_status_note

INLINE_CODE_RE = re.compile(r"`[^`]*`")
DEEP_COMMAND_RE = re.compile(
    r"^\s*!deep(?:\s+(express|standard|max|экспресс|стандарт|максимум))?\s+(.+?)\s*$",
    re.IGNORECASE,
)
DEEP_TAG_RE = re.compile(r"#deep\b", re.IGNORECASE)
TASK_LINE_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
FENCE_RE = re.compile(r"^\s*```")
LEVEL_MAP = {
    "express": "express",
    "standard": "standard",
    "max": "max",
    "экспресс": "express",
    "стандарт": "standard",
    "максимум": "max",
}


class DeepWatchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _normalize_question(text: str) -> str:
    return " ".join(text.split()).strip()


def _inbox_ref(question: str, level: str) -> str:
    return hashlib.sha256(f"{level}|{question.casefold()}".encode()).hexdigest()


def _match_brief_item(line: str, items: list[dict[str, object]]) -> dict[str, object] | None:
    plain_line = line.replace("\\", "")
    for item in items:
        url = item.get("url")
        if isinstance(url, str) and (url in line or url.replace(" ", "%20") in line):
            return item
        title = item.get("title")
        if isinstance(title, str) and title and title in plain_line:
            return item
    return None


def _checkbox_requests_deep(visible: str) -> bool:
    """Return True when a checked brief checkbox asks for a deep brief."""
    match = TASK_LINE_RE.match(visible)
    if match is None or match.group(1) not in ("x", "X"):
        return False
    label = match.group(2).casefold()
    return "🔍" in label or "разобрать" in label


def _brief_tags(text: str, items: list[dict[str, object]]) -> list[dict[str, object]]:
    matches: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    in_fence = False
    for line in text.splitlines():
        if FENCE_RE.match(line):
            in_fence = not in_fence
            current = None
            continue
        if in_fence:
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            current = None
            continue
        matched = _match_brief_item(line, items)
        if matched is not None:
            current = matched
        if current is None:
            continue
        visible = INLINE_CODE_RE.sub("", line)
        if DEEP_TAG_RE.search(visible) or _checkbox_requests_deep(visible):
            matches.append(current)
    return matches


async def handle_deep_watch(
    ctx: JobContext,
    payload: Any,
    *,
    config: DeepConfig,
) -> None:
    del payload
    now = ctx.clock.now()
    repo = DeepRepo(ctx.db)
    jobs = JobsRepo(ctx.db)
    created = 0
    note_errors: list[str] = []
    seen_inbox_refs: set[str] = set()

    ctx.set_progress(percent=10, message="scanning deep requests")

    inbox_path = ctx.config.vault_root / config.inbox_file
    if inbox_path.is_file():
        try:
            text = inbox_path.read_text(encoding="utf-8")
        except OSError as exc:
            note_errors.append(f"{config.inbox_file}: {exc}")
        else:
            in_fence = False
            for line in text.splitlines():
                if FENCE_RE.match(line):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                match = DEEP_COMMAND_RE.match(line)
                if match is None:
                    continue
                question = _normalize_question(match.group(2))
                if len(question) < 3:
                    continue
                level = LEVEL_MAP.get((match.group(1) or "").casefold(), config.default_level)
                ref = _inbox_ref(question, level)
                if ref in seen_inbox_refs:
                    continue
                seen_inbox_refs.add(ref)
                if repo.find_inbox_request_id(question=question, level=level) is not None:
                    continue
                request_id, was_created = repo.create_request(
                    source="inbox",
                    source_ref=ref,
                    question=question,
                    context={"line": line.strip(), "inbox_file": config.inbox_file},
                    level=level,
                    now=now,
                )
                if not was_created:
                    continue
                jobs.enqueue(
                    type="deep.research",
                    payload={"request_id": request_id},
                    priority=30 if level == "max" else (25 if level == "standard" else 20),
                    run_after=now,
                    max_attempts=2,
                    idempotency_key=f"deep:request:{request_id}",
                    now=now,
                )
                created += 1

    for note_path in repo.brief_note_paths(ctx.config.vault_root):
        items = repo.load_brief_items(note_path.name)
        if not items:
            continue
        try:
            text = note_path.read_text(encoding="utf-8")
        except OSError as exc:
            note_errors.append(f"{note_path.name}: {exc}")
            continue
        for item in _brief_tags(text, items):
            story_key = str(item.get("story_key") or "")
            if not story_key:
                continue
            source_ref = f"{note_path.name}:{story_key}"
            question = str(item.get("title") or "").strip()
            if not question:
                continue
            context: dict[str, object] = {
                "note_path": note_path.name,
                "story_key": story_key,
                "story_id": item.get("story_id"),
                "title": question,
                "url": item.get("url"),
                "source_id": item.get("source_id"),
                "topic_id": item.get("topic_id"),
                "contour": item.get("contour"),
            }
            request_id, was_created = repo.create_request(
                source="brief",
                source_ref=source_ref,
                question=question,
                context=context,
                level=config.brief_level,
                now=now,
            )
            if not was_created:
                continue
            jobs.enqueue(
                type="deep.research",
                payload={"request_id": request_id},
                priority=25
                if config.brief_level == "standard"
                else (30 if config.brief_level == "max" else 20),
                run_after=now,
                max_attempts=2,
                idempotency_key=f"deep:request:{request_id}",
                now=now,
            )
            created += 1

    for error in note_errors:
        ctx.log.warning("deep watch note error: %s", error, extra={"event": "deep_watch_error"})
    if config.status_note and (created or note_errors):
        write_deep_status_note(
            ctx,
            now=now,
            created_count=created,
            note_errors=tuple(note_errors),
        )

    ctx.log.info(
        "deep watch complete: created=%d",
        created,
        extra={"event": "deep_watch_completed", "deep_created": created},
    )
    ctx.set_progress(percent=100, message="deep requests scanned")
