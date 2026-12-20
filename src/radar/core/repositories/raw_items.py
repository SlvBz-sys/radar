"""Raw items repository: append-or-update-in-place with payload hashing."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from radar.core.contracts import RawEntry
from radar.core.db import Database
from radar.core.timeutil import format_utc


@dataclass(frozen=True, slots=True)
class UpsertStats:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0


def envelope_for_entry(entry: RawEntry) -> tuple[str, str]:
    """Return (canonical envelope JSON, sha256 hash) for a RawEntry.

    The envelope includes all normalized fields and the raw payload, so any change to the
    source record changes payload_hash and bumps revision on upsert.
    """
    envelope: dict[str, Any] = {
        "url": entry.url,
        "title": entry.title,
        "summary": entry.summary,
        "author": entry.author,
        "published_at": format_utc(entry.published_at) if entry.published_at else None,
        "payload": entry.payload,
    }
    encoded = json.dumps(
        envelope,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return encoded, digest


class RawItemsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def known_external_ids(self, source_id: str) -> frozenset[str]:
        with self._db.read() as conn:
            rows = conn.execute(
                "SELECT external_id FROM raw_items WHERE source_id = ?",
                (source_id,),
            ).fetchall()
        return frozenset(str(row["external_id"]) for row in rows)

    def upsert_entries(
        self,
        source_id: str,
        entries: Sequence[RawEntry],
        *,
        now: datetime,
    ) -> UpsertStats:
        """Insert new items, touch seen ones, bump revision when the envelope changed."""
        now_s = format_utc(now)
        inserted = updated = unchanged = 0

        with self._db.write() as conn:
            for entry in entries:
                envelope_json, payload_hash = envelope_for_entry(entry)
                published_s = (
                    format_utc(entry.published_at) if entry.published_at is not None else None
                )
                existing = conn.execute(
                    "SELECT id, payload_hash FROM raw_items "
                    "WHERE source_id = ? AND external_id = ?",
                    (source_id, entry.external_id),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO raw_items "
                        "(source_id, external_id, url, title, summary, author, published_at, "
                        "raw_payload, payload_hash, revision, first_seen_at, last_seen_at, "
                        "content_changed_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, NULL)",
                        (
                            source_id,
                            entry.external_id,
                            entry.url,
                            entry.title,
                            entry.summary,
                            entry.author,
                            published_s,
                            envelope_json,
                            payload_hash,
                            now_s,
                            now_s,
                        ),
                    )
                    inserted += 1
                elif str(existing["payload_hash"]) == payload_hash:
                    conn.execute(
                        "UPDATE raw_items SET last_seen_at = ? WHERE id = ?",
                        (now_s, int(existing["id"])),
                    )
                    unchanged += 1
                else:
                    conn.execute(
                        "UPDATE raw_items SET url = ?, title = ?, summary = ?, author = ?, "
                        "published_at = ?, raw_payload = ?, payload_hash = ?, "
                        "revision = revision + 1, last_seen_at = ?, content_changed_at = ? "
                        "WHERE id = ?",
                        (
                            entry.url,
                            entry.title,
                            entry.summary,
                            entry.author,
                            published_s,
                            envelope_json,
                            payload_hash,
                            now_s,
                            now_s,
                            int(existing["id"]),
                        ),
                    )
                    updated += 1

        return UpsertStats(inserted=inserted, updated=updated, unchanged=unchanged)
