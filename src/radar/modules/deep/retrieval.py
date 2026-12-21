"""Archive retrieval for deep research (FTS5 + raw items)."""

from __future__ import annotations

import html
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from radar.core.db import Database
from radar.core.timeutil import parse_utc

from .models import EvidenceItem

TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")
SPACE_RE = re.compile(r"\s+")

ARCHIVE_SQL = """
SELECT r.id AS raw_id, r.source_id, s.title AS source_title, r.title, r.url, r.summary,
       r.published_at, r.first_seen_at, bm25(raw_items_fts) AS rank
FROM raw_items_fts
JOIN raw_items AS r ON r.id = raw_items_fts.rowid
JOIN sources AS s ON s.id = r.source_id
WHERE raw_items_fts MATCH ?
ORDER BY rank ASC, r.id DESC
LIMIT ?
"""


@dataclass(frozen=True, slots=True)
class ArchiveHit:
    raw_item_id: int
    source_id: str
    source_title: str
    title: str
    url: str | None
    published_at: datetime | None
    excerpt: str


def clean_excerpt(text: str | None, *, max_chars: int) -> str:
    if not text:
        return ""
    cleaned = SCRIPT_STYLE_RE.sub(" ", text)
    cleaned = TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = SPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "…"
    return cleaned


def _fts_query(text: str) -> str | None:
    tokens = [token.casefold() for token in TOKEN_RE.findall(text)]
    unique: list[str] = []
    for token in tokens:
        if len(token) >= 2 and token not in unique:
            unique.append(token)
    if not unique:
        return None
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in unique[:12])


def search_archive(
    db: Database,
    query: str,
    *,
    limit: int,
    max_chars: int,
) -> list[ArchiveHit]:
    fts_query = _fts_query(query)
    if fts_query is None or limit <= 0:
        return []
    try:
        with db.read() as conn:
            rows = conn.execute(ARCHIVE_SQL, (fts_query, limit)).fetchall()
    except sqlite3.OperationalError:
        return []
    hits: list[ArchiveHit] = []
    for row in rows:
        published: datetime | None = None
        if row["published_at"] is not None:
            try:
                published = parse_utc(str(row["published_at"]))
            except ValueError:
                published = None
        title = str(row["title"] or "").strip() or f"Запись #{row['raw_id']}"
        hits.append(
            ArchiveHit(
                raw_item_id=int(row["raw_id"]),
                source_id=str(row["source_id"]),
                source_title=str(row["source_title"] or row["source_id"]),
                title=title,
                url=str(row["url"]) if row["url"] is not None else None,
                published_at=published,
                excerpt=clean_excerpt(
                    str(row["summary"]) if row["summary"] is not None else "",
                    max_chars=max_chars,
                ),
            )
        )
    return hits


def retrieve_archive_evidence(
    db: Database,
    queries: list[str],
    *,
    limit: int,
    max_chars: int,
) -> list[EvidenceItem]:
    hits: list[ArchiveHit] = []
    seen: set[int] = set()
    per_query = max(3, limit // max(1, len(queries)))
    for query in queries:
        for hit in search_archive(db, query, limit=per_query, max_chars=max_chars):
            if hit.raw_item_id in seen:
                continue
            seen.add(hit.raw_item_id)
            hits.append(hit)
            if len(hits) >= limit:
                break
        if len(hits) >= limit:
            break
    if len(hits) < limit:
        # Fill remaining slots from the original question keywords when planner queries are narrow.
        for hit in search_archive(db, " ".join(queries), limit=limit, max_chars=max_chars):
            if hit.raw_item_id in seen:
                continue
            seen.add(hit.raw_item_id)
            hits.append(hit)
            if len(hits) >= limit:
                break
    evidence: list[EvidenceItem] = []
    for index, hit in enumerate(hits[:limit], start=1):
        evidence.append(
            EvidenceItem(
                id=f"A{index}",
                kind="archive",
                title=hit.title,
                url=hit.url,
                source=hit.source_title,
                published_at=hit.published_at,
                excerpt=hit.excerpt,
            )
        )
    return evidence
