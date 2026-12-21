"""Per-item extraction: cleaning, hashing, language, topics, entities and versions."""

from __future__ import annotations

import json
from datetime import datetime

from radar.core.timeutil import format_utc

from .config import ProcessingConfig
from .models import ExtractedDocument, RawItem
from .taxonomy import Taxonomy, extract_versions, match_entities, match_topics
from .text import (
    canonicalize_url,
    clean_html_text,
    detect_language,
    normalize_whitespace,
    sha256_hex,
    tokenize,
)

BOILERPLATE_TEXTS = frozenset(
    {
        "comments",
        "comment",
        "read more",
        "continue reading",
        "click here",
        "permalink",
        "link",
        "source",
    }
)


def _payload_fallback_text(raw_payload: str) -> str:
    try:
        decoded: object = json.loads(raw_payload)
    except json.JSONDecodeError:
        return ""
    if not isinstance(decoded, dict):
        return ""
    payload = decoded.get("payload")
    if not isinstance(payload, dict):
        return ""
    content = payload.get("content")
    if isinstance(content, list):
        values: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("value"), str):
                values.append(str(item["value"]))
        if values:
            return "\n".join(values)
    if isinstance(content, str):
        return content
    body = payload.get("body")
    if isinstance(body, str):
        return body
    return ""


def extract_document(
    raw: RawItem,
    *,
    source_tags: tuple[str, ...],
    taxonomy: Taxonomy,
    stopwords: frozenset[str],
    config: ProcessingConfig,
    now: datetime,
) -> ExtractedDocument:
    title_clean = clean_html_text(raw.title, max_chars=500)
    body_source = raw.summary if raw.summary and raw.summary.strip() else None
    if body_source is None:
        body_source = _payload_fallback_text(raw.raw_payload)
    clean_text = clean_html_text(body_source, max_chars=config.max_text_chars)
    if clean_text.casefold() in BOILERPLATE_TEXTS:
        clean_text = ""

    title_tokens = tokenize(title_clean, stopwords)
    body_tokens = tokenize(clean_text, stopwords)
    all_tokens = title_tokens + body_tokens
    language = detect_language(f"{title_clean}\n{clean_text}")
    canonical_url = canonicalize_url(raw.url)
    url_hash = sha256_hex(canonical_url) if canonical_url is not None else None
    title_hash = sha256_hex(" ".join(title_tokens) or normalize_whitespace(title_clean).casefold())
    content_hash = sha256_hex(" ".join(all_tokens) or f"{title_clean}\n{clean_text}")

    topics = match_topics(all_tokens, taxonomy, source_tags)
    entities = match_entities(all_tokens, taxonomy, raw.source_id)
    versions = extract_versions(
        title_clean,
        clean_text,
        taxonomy,
        [entity.entity_key for entity in entities],
    )
    effective_at = raw.published_at if raw.published_at is not None else raw.first_seen_at

    return ExtractedDocument(
        raw_item_id=raw.id,
        source_id=raw.source_id,
        processed_revision=raw.revision,
        processed_at=format_utc(now),
        effective_at=effective_at,
        published_at=raw.published_at,
        title_clean=title_clean,
        clean_text=clean_text,
        language=language,
        canonical_url=canonical_url,
        url_hash=url_hash,
        title_hash=title_hash,
        content_hash=content_hash,
        topics=topics,
        entities=entities,
        versions=versions,
    )
