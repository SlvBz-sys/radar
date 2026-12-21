"""Deep research pipeline: planner -> archive/web evidence -> writer -> verifier."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from radar.ai.client import (
    AiClient,
    WebSearchOutcome,
    extract_json_object,
)
from radar.ai.config import AiConfig, load_ai_config
from radar.core.contracts import JobContext
from radar.core.db import Database
from radar.core.errors import ConfigError, ConflictError, PermanentJobError, RetryableJobError
from radar.core.vault.paths import slugify

from .config import DeepConfig
from .fetch import PageFetchError, fetch_page_text
from .models import (
    DeepBrief,
    DeepClaim,
    DeepRequest,
    DeepSection,
    EvidenceItem,
    ResearchPlan,
)
from .repository import DeepRepo
from .retrieval import clean_excerpt, retrieve_archive_evidence
from .status import write_deep_status_note

TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
MD_SPECIAL_RE = re.compile(r"([\\\[\]*_`])")

PLANNER_SYSTEM_PROMPT = (
    "You plan a short technical research brief grounded in a local news archive and optional "
    "web search. Return ONLY a JSON object: "
    '{"queries": ["search query", ...], "subquestions": ["...", ...]}. '
    "Give 2-5 concise search queries covering the question and its context. "
    "Do not answer the question yet and do not include markdown fences."
)

WRITER_SYSTEM_PROMPT = (
    "You are a careful technical analyst and editor. Write a deep brief in Russian, grounded "
    "ONLY in the provided evidence. Never invent facts, dates, versions or links: every factual "
    "claim must cite one or more evidence ids from the provided list. If evidence is weak or "
    "conflicting, say so and lower confidence. Return ONLY a JSON object (no markdown fences) "
    "with keys: title (string), summary (2-4 sentences), sections (array of "
    "{heading, body}), claims (array of {id (integer), text, evidence_ids (array of strings), "
    'kind ("fact"|"opinion"|"forecast")}), open_questions (array of strings), '
    'confidence ("low"|"medium"|"high").'
)

VERIFIER_SYSTEM_PROMPT = (
    "You verify a draft research brief against its evidence. For every claim id, decide whether "
    "the cited evidence ids support the claim; do not require external knowledge. Return ONLY a "
    "JSON object: "
    '{"verdicts": [{"id": 1, "supported": true, "comment": "short Russian note"}], '
    '"confidence": "low"|"medium"|"high", "notes": "short Russian note"}.'
)


class DeepResearchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: int = Field(ge=1)


class DeepUnavailableError(Exception):
    """Permanent unavailability (missing key, budget, no evidence)."""


class DeepGenerationError(Exception):
    """Transient generation failure worth retrying."""


def escape_md(text: str) -> str:
    return MD_SPECIAL_RE.sub(r"\\\1", text)


def _fallback_queries(question: str, limit: int) -> list[str]:
    tokens: list[str] = []
    for token in TOKEN_RE.findall(question.casefold()):
        if len(token) >= 3 and token not in tokens:
            tokens.append(token)
        if len(tokens) >= 8:
            break
    if not tokens:
        return [question]
    queries = [" ".join(tokens)]
    if len(tokens) >= 2:
        for index in range(0, min(len(tokens), limit * 2), 2):
            part = " ".join(tokens[index : index + 2])
            if part not in queries:
                queries.append(part)
            if len(queries) >= limit:
                break
    return queries[:limit]


def _parse_str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if isinstance(item, str) and item.strip()]


def _plan_from_json(content: str, question: str, config: DeepConfig) -> ResearchPlan:
    try:
        parsed = extract_json_object(content)
    except ValueError, json.JSONDecodeError:
        return ResearchPlan(
            queries=tuple(_fallback_queries(question, config.max_plan_queries)),
            subquestions=(),
        )
    queries = _parse_str_list(parsed.get("queries"))[: config.max_plan_queries]
    if not queries:
        queries = _fallback_queries(question, config.max_plan_queries)
    subquestions = _parse_str_list(parsed.get("subquestions"))[:6]
    return ResearchPlan(queries=tuple(queries), subquestions=tuple(subquestions))


def _evidence_for_prompt(evidence: list[EvidenceItem]) -> list[dict[str, object]]:
    return [
        {
            "id": item.id,
            "kind": item.kind,
            "title": item.title,
            "url": item.url,
            "source": item.source,
            "published_at": (
                item.published_at.astimezone(ZoneInfo("UTC")).date().isoformat()
                if item.published_at is not None
                else None
            ),
            "excerpt": item.excerpt,
        }
        for item in evidence
    ]


def _brief_from_writer_json(
    content: str,
    *,
    question: str,
    evidence: list[EvidenceItem],
) -> DeepBrief:
    try:
        parsed = extract_json_object(content)
    except (ValueError, json.JSONDecodeError) as exc:
        raise DeepGenerationError(f"writer returned invalid JSON: {exc}") from exc
    known_ids = {item.id for item in evidence}
    title = str(parsed.get("title") or question[:120]).strip() or question[:120]
    summary = str(parsed.get("summary") or "").strip()
    if not summary:
        raise DeepGenerationError("writer returned empty summary")
    sections: list[DeepSection] = []
    raw_sections = parsed.get("sections")
    if isinstance(raw_sections, list):
        for item in raw_sections:
            if not isinstance(item, dict):
                continue
            heading = str(item.get("heading") or "").strip()
            body = str(item.get("body") or "").strip()
            if heading and body:
                sections.append(DeepSection(heading=heading, body=body))
    claims: list[DeepClaim] = []
    raw_claims = parsed.get("claims")
    if isinstance(raw_claims, list):
        for index, item in enumerate(raw_claims, start=1):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            raw_ids = item.get("evidence_ids")
            ids = tuple(
                dict.fromkeys(
                    str(value)
                    for value in (raw_ids if isinstance(raw_ids, list) else [])
                    if str(value) in known_ids
                )
            )
            kind = str(item.get("kind") or "fact").strip().lower()
            if kind not in ("fact", "opinion", "forecast"):
                kind = "fact"
            claims.append(
                DeepClaim(
                    id=int(item.get("id") or index),
                    text=text,
                    evidence_ids=ids,
                    kind=kind,
                )
            )
    open_questions = _parse_str_list(parsed.get("open_questions"))
    confidence = str(parsed.get("confidence") or "medium").strip().lower()
    if confidence not in ("low", "medium", "high"):
        confidence = "medium"
    return DeepBrief(
        title=title[:200],
        summary=summary,
        sections=tuple(sections),
        claims=tuple(claims),
        open_questions=tuple(open_questions),
        confidence=confidence,
        evidence=tuple(evidence),
    )


def _apply_verdicts(brief: DeepBrief, content: str) -> DeepBrief | None:
    try:
        parsed = extract_json_object(content)
    except ValueError, json.JSONDecodeError:
        return None
    verdicts = parsed.get("verdicts")
    by_id: dict[int, tuple[bool | None, str | None]] = {}
    if isinstance(verdicts, list):
        for item in verdicts:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if not isinstance(raw_id, (int, str)):
                continue
            try:
                claim_id = int(raw_id)
            except ValueError:
                continue
            supported = item.get("supported")
            comment = item.get("comment")
            by_id[claim_id] = (
                bool(supported) if isinstance(supported, bool) else None,
                str(comment).strip() if isinstance(comment, str) and comment.strip() else None,
            )
    updated_claims: list[DeepClaim] = []
    for claim in brief.claims:
        verdict = by_id.get(claim.id)
        if verdict is None:
            updated_claims.append(claim)
        else:
            updated_claims.append(replace(claim, supported=verdict[0], comment=verdict[1]))
    confidence = str(parsed.get("confidence") or brief.confidence).strip().lower()
    if confidence not in ("low", "medium", "high"):
        confidence = brief.confidence
    notes = str(parsed.get("notes") or "").strip()
    return replace(
        brief,
        claims=tuple(updated_claims),
        confidence=confidence,
        verifier_notes=notes,
        verification_failed=False,
    )


PageFetcher = Callable[[str], Awaitable[str]]


async def _web_evidence(
    client: AiClient,
    queries: list[str],
    *,
    config: DeepConfig,
    now: datetime,
    spent: float,
    page_fetcher: PageFetcher | None = None,
) -> tuple[list[EvidenceItem], float, list[str]]:
    if not config.web_enabled or config.max_web_queries <= 0:
        return [], spent, []
    evidence: list[EvidenceItem] = []
    errors: list[str] = []
    seen_urls: set[str] = set()

    async def fetch_page(url: str) -> str:
        if page_fetcher is not None:
            return await page_fetcher(url)
        return await fetch_page_text(
            url,
            max_chars=config.max_evidence_chars,
            max_bytes=config.max_page_bytes,
            timeout_seconds=config.fetch_timeout_seconds,
        )

    for query in queries[: config.max_web_queries]:
        if spent + 0.01 > config.request_budget_usd:
            errors.append("request budget reached before web search")
            break
        outcome: WebSearchOutcome = await client.web_search(query, now=now)
        spent += outcome.cost_usd
        if outcome.error:
            errors.append(f"web search failed: {outcome.error}")
            continue
        if outcome.skipped_reason:
            errors.append(f"web search skipped: {outcome.skipped_reason}")
            break
        for result in outcome.results:
            if result.url in seen_urls:
                continue
            seen_urls.add(result.url)
            excerpt = clean_excerpt(result.content, max_chars=config.max_evidence_chars)
            source_label = "web"
            if config.fetch_pages:
                try:
                    page_text = await fetch_page(result.url)
                except PageFetchError as exc:
                    errors.append(f"page fetch failed: {result.url}: {exc}")
                except Exception as exc:
                    errors.append(f"page fetch failed: {result.url}: {type(exc).__name__}: {exc}")
                else:
                    cleaned = clean_excerpt(page_text, max_chars=config.max_evidence_chars)
                    if cleaned:
                        excerpt = cleaned
                        source_label = "web · page"
                    else:
                        errors.append(f"page fetch failed: {result.url}: no readable text")
            evidence.append(
                EvidenceItem(
                    id=f"W{len(evidence) + 1}",
                    kind="web",
                    title=result.title or result.url,
                    url=result.url,
                    source=source_label,
                    published_at=result.published_at,
                    excerpt=excerpt,
                )
            )
            if len(evidence) >= config.max_web_results:
                break
        if len(evidence) >= config.max_web_results:
            break
    return evidence, spent, errors


def _make_client(db: Database, config: AiConfig | None = None) -> AiClient:
    ai_config = config if config is not None else load_ai_config()
    return AiClient(ai_config, db, module="deep")


async def research_request(
    db: Database,
    request: DeepRequest,
    *,
    config: DeepConfig,
    now: datetime,
    ai_client: AiClient | None = None,
    page_fetcher: PageFetcher | None = None,
) -> tuple[DeepBrief, list[EvidenceItem], list[str], float]:
    """Run planner/retrieval/writer/verifier; returns brief, evidence, warnings, estimated cost."""
    if ai_client is None:
        try:
            ai_client = _make_client(db)
        except ConfigError as exc:
            raise DeepUnavailableError(f"invalid AI config: {exc}") from exc
        if not ai_client.is_configured:
            raise DeepUnavailableError("AI API key is not configured (OPENCODE_API_KEY)")

    spent = 0.0
    warnings: list[str] = []

    if request.level == "express":
        plan = ResearchPlan(
            queries=tuple(_fallback_queries(request.question, config.max_plan_queries)),
            subquestions=(),
        )
    else:
        planner = await ai_client.chat(
            system_prompt=PLANNER_SYSTEM_PROMPT,
            user_content=json.dumps(
                {
                    "question": request.question,
                    "level": request.level,
                    "context": request.context,
                    "today": now.date().isoformat(),
                },
                ensure_ascii=False,
            ),
            mode="fast",
            operation="deep_plan",
            max_output_tokens=1000,
            now=now,
        )
        spent += planner.cost_usd
        if planner.content is None:
            if planner.skipped_reason in ("no_api_key", "disabled"):
                raise DeepUnavailableError("AI client is not available")
            if planner.skipped_reason == "budget_exceeded":
                raise DeepUnavailableError("AI budget limit reached")
            warnings.append(f"planner fallback: {planner.error or planner.skipped_reason}")
            plan = ResearchPlan(
                queries=tuple(_fallback_queries(request.question, config.max_plan_queries)),
                subquestions=(),
            )
        else:
            plan = _plan_from_json(planner.content, request.question, config)

    archive = retrieve_archive_evidence(
        db,
        [request.question, *plan.queries],
        limit=config.max_archive_items,
        max_chars=config.max_evidence_chars,
    )
    evidence: list[EvidenceItem] = list(archive)
    if request.level in ("standard", "max"):
        web_items, spent, web_errors = await _web_evidence(
            ai_client,
            list(plan.queries),
            config=config,
            now=now,
            spent=spent,
            page_fetcher=page_fetcher,
        )
        evidence.extend(web_items)
        warnings.extend(web_errors)

    if not evidence:
        raise DeepUnavailableError(
            "no relevant evidence found in archive or web; enable web search or clarify question"
        )

    writer_mode: Literal["fast", "strong"] = "fast" if request.level == "express" else "strong"
    writer = await ai_client.chat(
        system_prompt=WRITER_SYSTEM_PROMPT,
        user_content=json.dumps(
            {
                "question": request.question,
                "level": request.level,
                "context": request.context,
                "subquestions": list(plan.subquestions),
                "today": now.date().isoformat(),
                "evidence": _evidence_for_prompt(evidence),
            },
            ensure_ascii=False,
        ),
        mode=writer_mode,
        operation="deep_writer",
        max_output_tokens=4000,
        now=now,
    )
    spent += writer.cost_usd
    if writer.content is None:
        if writer.skipped_reason in ("no_api_key", "disabled"):
            raise DeepUnavailableError("AI client is not available")
        if writer.skipped_reason == "budget_exceeded":
            raise DeepUnavailableError("AI budget limit reached")
        raise DeepGenerationError(f"writer failed: {writer.error or writer.skipped_reason}")
    if spent > config.request_budget_usd:
        raise DeepUnavailableError("request budget exceeded after writer call")
    brief = _brief_from_writer_json(
        writer.content,
        question=request.question,
        evidence=evidence,
    )

    should_verify = (
        request.level in ("standard", "max") and spent + 0.01 <= config.request_budget_usd
    )
    if should_verify and brief.claims:
        verifier = await ai_client.chat(
            system_prompt=VERIFIER_SYSTEM_PROMPT,
            user_content=json.dumps(
                {
                    "question": request.question,
                    "claims": [
                        {
                            "id": claim.id,
                            "text": claim.text,
                            "evidence_ids": list(claim.evidence_ids),
                            "kind": claim.kind,
                        }
                        for claim in brief.claims
                    ],
                    "evidence": _evidence_for_prompt(evidence),
                },
                ensure_ascii=False,
            ),
            mode="fast",
            operation="deep_verify",
            max_output_tokens=4000,
            now=now,
        )
        spent += verifier.cost_usd
        if verifier.content is not None:
            verified = _apply_verdicts(brief, verifier.content)
            if verified is not None:
                brief = verified
            else:
                brief = replace(brief, verification_failed=True)
                warnings.append("verifier returned invalid JSON")
        else:
            if verifier.skipped_reason == "budget_exceeded":
                warnings.append("verifier skipped: budget exceeded")
            else:
                warnings.append(f"verifier fallback: {verifier.error or verifier.skipped_reason}")
            brief = replace(brief, verification_failed=True)
    elif request.level == "max" and brief.claims:
        brief = replace(brief, verification_failed=True)
        warnings.append("verifier skipped: request budget reached")

    return brief, evidence, warnings, spent


def _evidence_views(evidence: list[EvidenceItem]) -> list[dict[str, str]]:
    views: list[dict[str, str]] = []
    for item in evidence:
        title = escape_md(item.title.strip() or item.id)
        if item.url:
            safe_url = item.url.replace(" ", "%20").replace("<", "%3C").replace(">", "%3E")
            link_md = f"[{title}](<{safe_url}>)"
        else:
            link_md = f"**{title}**"
        date_part = (
            item.published_at.astimezone(ZoneInfo("UTC")).date().isoformat()
            if item.published_at is not None
            else "дата неизвестна"
        )
        views.append(
            {
                "id": item.id,
                "link_md": link_md,
                "meta": f"{item.source} · {date_part}",
                "excerpt": escape_md(item.excerpt),
            }
        )
    return views


async def _write_note(
    ctx: JobContext,
    *,
    request: DeepRequest,
    brief: DeepBrief,
    config: DeepConfig,
    now: datetime,
    warnings: list[str],
) -> str:
    local_date = now.astimezone(ZoneInfo(config.timezone)).date().isoformat()
    slug = slugify(brief.title or request.question, max_length=60)
    evidence_views = _evidence_views(list(brief.evidence))
    read_minutes = max(
        1,
        round(len((brief.summary + " ".join(s.body for s in brief.sections)).split()) / 180),
    )
    frontmatter: dict[str, Any] = {
        "type": "deep-brief",
        "generator": "deep",
        "owner": "module:deep",
        "request_id": request.id,
        "level": request.level,
        "created": local_date,
        "confidence": brief.confidence,
        "sources": len({item.url for item in brief.evidence if item.url}) or len(brief.evidence),
        "read_minutes": read_minutes,
    }
    context = {
        "brief": brief,
        "request": request,
        "evidence_views": evidence_views,
        "created": local_date,
        "read_minutes": read_minutes,
        "unsupported_count": sum(1 for c in brief.claims if c.supported is False),
        "supported_count": sum(1 for c in brief.claims if c.supported is True),
        "warnings": warnings,
    }
    for attempt in range(1, 11):
        suffix = "" if attempt == 1 else f"-{attempt}"
        path = f"deep/{local_date}-{slug}{suffix}.md"
        try:
            ctx.vault.create_note(
                owner="module:deep",
                path=path,
                template="deep:brief.md.j2",
                context=context,
                frontmatter=frontmatter,
            )
            return path
        except ConflictError:
            continue
        except Exception:
            raise
    path = f"deep/{local_date}-{slug}-{request.id}.md"
    ctx.vault.create_note(
        owner="module:deep",
        path=path,
        template="deep:brief.md.j2",
        context=context,
        frontmatter=frontmatter,
    )
    return path


async def handle_deep_research(
    ctx: JobContext,
    payload: Any,
    *,
    config: DeepConfig,
) -> None:
    model = (
        payload
        if isinstance(payload, DeepResearchPayload)
        else DeepResearchPayload.model_validate(payload)
    )
    now = ctx.clock.now()
    repo = DeepRepo(ctx.db)
    request = repo.get_request(model.request_id)
    if request is None:
        raise PermanentJobError(f"deep request {model.request_id} not found")
    if request.status == "done":
        ctx.log.info("deep request %d already done; skipping", request.id)
        return
    repo.mark_running(request.id, now=now)
    ctx.set_progress(percent=10, message=f"deep research #{request.id}: planning")
    try:
        brief, evidence, warnings, spent = await research_request(
            ctx.db,
            request,
            config=config,
            now=now,
        )
    except DeepUnavailableError as exc:
        repo.mark_failed(request.id, error=str(exc), now=now)
        write_deep_status_note(ctx, now=now)
        ctx.log.warning(
            "deep request %d unavailable: %s",
            request.id,
            exc,
            extra={"event": "deep_unavailable", "deep_request_id": request.id},
        )
        ctx.set_progress(percent=100, message="deep request failed")
        return
    except DeepGenerationError as exc:
        repo.mark_failed(request.id, error=str(exc), now=now)
        write_deep_status_note(ctx, now=now)
        raise RetryableJobError(str(exc)) from exc

    ctx.set_progress(percent=80, message=f"deep research #{request.id}: writing note")
    brief = replace(brief, evidence=tuple(evidence))
    note_path = await _write_note(
        ctx,
        request=request,
        brief=brief,
        config=config,
        now=now,
        warnings=warnings,
    )
    repo.mark_done(request.id, result_path=note_path, now=now)
    write_deep_status_note(ctx, now=now)

    unsupported = sum(1 for claim in brief.claims if claim.supported is False)
    if warnings:
        ctx.log.warning(
            "deep request %d completed with warnings: %s",
            request.id,
            "; ".join(warnings),
            extra={"event": "deep_warnings", "deep_request_id": request.id},
        )
    ctx.log.info(
        "deep brief created: %s (#%d, evidence=%d, claims=%d, unsupported=%d, cost~%.4f)",
        note_path,
        request.id,
        len(evidence),
        len(brief.claims),
        unsupported,
        spent,
        extra={
            "event": "deep_brief_created",
            "deep_request_id": request.id,
            "deep_path": note_path,
            "deep_evidence": len(evidence),
            "deep_claims": len(brief.claims),
            "deep_unsupported": unsupported,
        },
    )
    ctx.set_progress(percent=100, message="deep research complete")
