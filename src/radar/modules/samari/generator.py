"""AI lesson and lab generation for samari (planner-free, concept-driven)."""

from __future__ import annotations

import html
import json
import re
import sqlite3
from datetime import datetime

from radar.ai.client import AiClient, extract_json_object
from radar.ai.config import AiConfig, load_ai_config
from radar.core.db import Database
from radar.core.errors import ConfigError

from .config import SamariConfig
from .models import (
    ConceptRow,
    LabContent,
    LabStep,
    LessonContent,
    QuizItem,
    SourceItem,
)

TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")
MD_SPECIAL_RE = re.compile(r"([\\\[\]*_`])")
ARCHIVE_SQL = """
SELECT r.title, r.url, r.summary, s.title AS source_title
FROM raw_items_fts
JOIN raw_items AS r ON r.id = raw_items_fts.rowid
JOIN sources AS s ON s.id = r.source_id
WHERE raw_items_fts MATCH ?
ORDER BY bm25(raw_items_fts) ASC, r.id DESC
LIMIT ?
"""

LESSON_SYSTEM_PROMPT = (
    "You are a careful Linux administration mentor for a beginner working on Debian/Ubuntu "
    "and Proxmox. Write a 10-15 minute lesson in Russian about ONE concept. Ground every "
    "command, flag and fact in man pages or official documentation; if unsure, say so. "
    "Never invent flags. Do not repeat prerequisites in depth — mention them briefly. "
    "Return ONLY a JSON object (no markdown fences) with keys: "
    "title (string), why (markdown), essence (markdown, 2-4 sentences), "
    "mental_model (markdown), commands (markdown with bash blocks and how to read output), "
    "mistakes (markdown), quiz (array of {question, answer}, 3 items), "
    "practice (markdown, safe in a test VM/LXC), connections (markdown, links to previous "
    "concepts), sources_note (short string, optional)."
)

LAB_SYSTEM_PROMPT = (
    "You are a careful Linux administration instructor. Design a 20-30 minute practical "
    "lab in Russian for the concepts from this week. Work MUST happen only on a test VM "
    "('linux-lab') or disposable container; never on a working VM or host. Mark destructive "
    "commands explicitly and explain how to undo them. Ground commands in man pages. "
    "Return ONLY a JSON object (no markdown fences) with keys: "
    "title (string), goal (string), prereqs (array of strings with VM/access requirements), "
    "steps (array of {title, commands (bash, markdown), expected, troubleshooting}), "
    "final_checks (array of strings, 3-5 checkboxes)."
)


class SamariUnavailableError(Exception):
    """Permanent unavailability (missing key, budget, no frontier concept)."""


class SamariGenerationError(Exception):
    """Transient generation/parsing failure worth retrying."""


def escape_md(text: str) -> str:
    return MD_SPECIAL_RE.sub(r"\\\1", text)


def clean_text(value: str | None, *, max_chars: int = 300) -> str:
    if not value:
        return ""
    cleaned = TAG_RE.sub(" ", value)
    cleaned = html.unescape(cleaned)
    cleaned = SPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "…"
    return cleaned


def _make_client(db: Database) -> AiClient:
    return AiClient(load_ai_config(), db, module="samari")


def _model_for(ai_client: AiClient, mode: str) -> str:
    getter = getattr(ai_client, "model_for", None)
    if callable(getter):
        value: object = getter(mode)
        if isinstance(value, str) and value:
            return value
    return "unknown"


def _fts_query(concept: ConceptRow) -> str | None:
    tokens: list[str] = []
    for raw in (concept.title, *concept.prereqs):
        for token in TOKEN_RE.findall(raw.casefold()):
            if len(token) >= 3 and token not in tokens:
                tokens.append(token)
    if not tokens:
        return None
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens[:10])


def archive_sources(
    db: Database,
    concept: ConceptRow,
    *,
    limit: int,
    max_chars: int = 300,
) -> list[SourceItem]:
    if limit <= 0:
        return []
    query = _fts_query(concept)
    if query is None:
        return []
    try:
        with db.read() as conn:
            rows = conn.execute(ARCHIVE_SQL, (query, limit)).fetchall()
    except sqlite3.OperationalError:
        return []
    sources: list[SourceItem] = []
    for row in rows:
        title = str(row["title"] or "").strip() or "Архивная запись"
        url = str(row["url"]) if row["url"] is not None else None
        excerpt = clean_text(
            str(row["summary"]) if row["summary"] is not None else "", max_chars=max_chars
        )
        sources.append(
            SourceItem(
                title=title,
                url=url,
                source=str(row["source_title"] or "archive"),
                excerpt=excerpt,
            )
        )
    return sources


async def collect_sources(
    db: Database,
    ai_client: AiClient,
    concept: ConceptRow,
    config: SamariConfig,
    *,
    now: datetime,
) -> tuple[list[SourceItem], float, list[str]]:
    sources: list[SourceItem] = []
    warnings: list[str] = []
    spent = 0.0
    seen: set[str] = set()

    if config.web_search_enabled and config.max_search_queries > 0 and config.max_sources > 0:
        query = f"{concept.title} Linux man page"
        outcome = await ai_client.web_search(
            query,
            operation="samari_search",
            now=now,
        )
        spent += outcome.cost_usd
        if outcome.error:
            warnings.append(f"web search failed: {outcome.error}")
        elif outcome.skipped_reason:
            warnings.append(f"web search skipped: {outcome.skipped_reason}")
        else:
            for result in outcome.results:
                key = result.url
                if key in seen:
                    continue
                seen.add(key)
                sources.append(
                    SourceItem(
                        title=result.title or result.url,
                        url=result.url,
                        source="web",
                        excerpt=clean_text(result.content, max_chars=300),
                    )
                )
                if len(sources) >= config.max_sources:
                    break

    if len(sources) < config.max_sources and config.max_archive_items > 0:
        for item in archive_sources(db, concept, limit=config.max_archive_items):
            key = item.url or item.title
            if key in seen:
                continue
            seen.add(key)
            sources.append(item)
            if len(sources) >= config.max_sources:
                break
    return sources, spent, warnings


def parse_lesson_json(content: str) -> LessonContent:
    try:
        parsed = extract_json_object(content)
    except ValueError as exc:
        raise SamariGenerationError(f"lesson writer returned invalid JSON: {exc}") from exc

    def text_field(name: str) -> str:
        value = parsed.get(name)
        return str(value).strip() if isinstance(value, str) else ""

    title = text_field("title")
    essence = text_field("essence")
    mental_model = text_field("mental_model")
    if not title or not essence or not mental_model:
        raise SamariGenerationError("lesson writer returned empty title/essence/mental_model")
    quiz: list[QuizItem] = []
    raw_quiz = parsed.get("quiz")
    if isinstance(raw_quiz, list):
        for item in raw_quiz:
            if not isinstance(item, dict):
                continue
            question = str(item.get("question") or "").strip()
            answer = str(item.get("answer") or "").strip()
            if question and answer:
                quiz.append(QuizItem(question=question, answer=answer))
    return LessonContent(
        title=title[:200],
        why=text_field("why"),
        essence=essence,
        mental_model=mental_model,
        commands=text_field("commands"),
        mistakes=text_field("mistakes"),
        quiz=tuple(quiz[:5]),
        practice=text_field("practice"),
        connections=text_field("connections"),
        sources_note=text_field("sources_note"),
    )


async def generate_lesson(
    db: Database,
    concept: ConceptRow,
    *,
    prereq_titles: list[str],
    config: SamariConfig,
    now: datetime,
    ai_client: AiClient | None = None,
) -> tuple[LessonContent, list[SourceItem], list[str], str, float]:
    if ai_client is None:
        try:
            ai_client = _make_client(db)
        except ConfigError as exc:
            raise SamariUnavailableError(f"invalid AI config: {exc}") from exc
        if not ai_client.is_configured:
            raise SamariUnavailableError("AI API key is not configured (OPENCODE_API_KEY)")

    sources, spent, warnings = await collect_sources(db, ai_client, concept, config, now=now)
    user_payload = {
        "concept": {
            "id": concept.concept_id,
            "title": concept.title,
            "domain": concept.domain,
            "difficulty": concept.difficulty,
        },
        "prerequisites_already_known": prereq_titles,
        "sources": [
            {"title": item.title, "url": item.url, "source": item.source, "excerpt": item.excerpt}
            for item in sources
        ],
        "today": now.date().isoformat(),
    }
    outcome = await ai_client.chat(
        system_prompt=LESSON_SYSTEM_PROMPT,
        user_content=json.dumps(user_payload, ensure_ascii=False),
        mode="strong",
        operation="samari_lesson",
        max_output_tokens=4000,
        now=now,
    )
    spent += outcome.cost_usd
    if outcome.content is None:
        if outcome.skipped_reason in ("no_api_key", "disabled"):
            raise SamariUnavailableError("AI client is not available")
        if outcome.skipped_reason == "budget_exceeded":
            raise SamariUnavailableError("AI budget limit reached")
        if outcome.skipped_reason == "storage_error":
            raise SamariUnavailableError(f"AI storage error: {outcome.error}")
        raise SamariGenerationError(
            f"lesson writer failed: {outcome.error or outcome.skipped_reason}"
        )
    if spent > config.request_budget_usd:
        raise SamariUnavailableError("samari lesson budget exceeded")
    content = parse_lesson_json(outcome.content)
    return content, sources, warnings, _model_for(ai_client, "strong"), spent


def parse_lab_json(content: str) -> LabContent:
    try:
        parsed = extract_json_object(content)
    except ValueError as exc:
        raise SamariGenerationError(f"lab writer returned invalid JSON: {exc}") from exc

    def text_field(name: str) -> str:
        value = parsed.get(name)
        return str(value).strip() if isinstance(value, str) else ""

    title = text_field("title")
    goal = text_field("goal")
    if not title or not goal:
        raise SamariGenerationError("lab writer returned empty title/goal")
    raw_prereqs = parsed.get("prereqs")
    prereqs = tuple(
        str(item).strip()
        for item in (raw_prereqs if isinstance(raw_prereqs, list) else [])
        if isinstance(item, str) and item.strip()
    )
    steps: list[LabStep] = []
    raw_steps = parsed.get("steps")
    if isinstance(raw_steps, list):
        for item in raw_steps:
            if not isinstance(item, dict):
                continue
            step_title = str(item.get("title") or "").strip()
            if not step_title:
                continue
            steps.append(
                LabStep(
                    title=step_title,
                    commands=str(item.get("commands") or "").strip(),
                    expected=str(item.get("expected") or "").strip(),
                    troubleshooting=str(item.get("troubleshooting") or "").strip(),
                )
            )
    if not steps:
        raise SamariGenerationError("lab writer returned no steps")
    raw_checks = parsed.get("final_checks")
    final_checks = tuple(
        str(item).strip()
        for item in (raw_checks if isinstance(raw_checks, list) else [])
        if isinstance(item, str) and item.strip()
    )
    return LabContent(
        title=title[:200],
        goal=goal,
        prereqs=prereqs,
        steps=tuple(steps[:12]),
        final_checks=final_checks[:8],
    )


async def generate_lab(
    db: Database,
    concepts: list[ConceptRow],
    *,
    config: SamariConfig,
    now: datetime,
    ai_client: AiClient | None = None,
) -> tuple[LabContent, list[SourceItem], list[str], str, float]:
    if ai_client is None:
        try:
            ai_client = _make_client(db)
        except ConfigError as exc:
            raise SamariUnavailableError(f"invalid AI config: {exc}") from exc
        if not ai_client.is_configured:
            raise SamariUnavailableError("AI API key is not configured (OPENCODE_API_KEY)")

    sources: list[SourceItem] = []
    warnings: list[str] = []
    spent = 0.0
    if concepts:
        sources, spent, warnings = await collect_sources(
            db, ai_client, concepts[0], config, now=now
        )
    payload = {
        "concepts": [
            {
                "id": concept.concept_id,
                "title": concept.title,
                "domain": concept.domain,
                "difficulty": concept.difficulty,
            }
            for concept in concepts
        ],
        "sources": [
            {"title": item.title, "url": item.url, "source": item.source, "excerpt": item.excerpt}
            for item in sources
        ],
        "today": now.date().isoformat(),
    }
    outcome = await ai_client.chat(
        system_prompt=LAB_SYSTEM_PROMPT,
        user_content=json.dumps(payload, ensure_ascii=False),
        mode="strong",
        operation="samari_lab",
        max_output_tokens=3500,
        now=now,
    )
    spent += outcome.cost_usd
    if outcome.content is None:
        if outcome.skipped_reason in ("no_api_key", "disabled"):
            raise SamariUnavailableError("AI client is not available")
        if outcome.skipped_reason == "budget_exceeded":
            raise SamariUnavailableError("AI budget limit reached")
        if outcome.skipped_reason == "storage_error":
            raise SamariUnavailableError(f"AI storage error: {outcome.error}")
        raise SamariGenerationError(f"lab writer failed: {outcome.error or outcome.skipped_reason}")
    if spent > config.request_budget_usd:
        raise SamariUnavailableError("samari lab budget exceeded")
    content = parse_lab_json(outcome.content)
    return content, sources, warnings, _model_for(ai_client, "strong"), spent


def source_views(sources: list[SourceItem]) -> list[dict[str, str]]:
    views: list[dict[str, str]] = []
    for item in sources:
        title = escape_md(item.title.strip() or "Источник")
        if item.url:
            safe_url = item.url.replace(" ", "%20").replace("<", "%3C").replace(">", "%3E")
            link_md = f"[{title}](<{safe_url}>)"
        else:
            link_md = f"**{title}**"
        views.append(
            {
                "title": title,
                "link_md": link_md,
                "meta": item.source,
                "excerpt": escape_md(item.excerpt),
            }
        )
    return views


def resolve_ai_config() -> AiConfig:
    """Small helper for diagnostics/tests."""
    return load_ai_config()
