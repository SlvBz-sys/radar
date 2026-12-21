"""SQL repository for stack inventory and alerts."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Sequence
from datetime import datetime

from radar.core.db import Database
from radar.core.timeutil import format_utc, parse_utc

from .models import RawCandidate, StackAlert, StackAlertRow, StackItem, StackSummary

RAW_QUERY = """
SELECT r.id, r.source_id, r.title, r.summary, r.url, r.published_at, r.first_seen_at,
       s.adapter, s.tags_json
FROM raw_items AS r
JOIN sources AS s ON s.id = r.source_id
WHERE COALESCE(r.published_at, r.first_seen_at) >= ?
ORDER BY COALESCE(r.published_at, r.first_seen_at) DESC, r.id DESC
LIMIT 2000
"""

ALERT_SUMMARY_QUERY = """
SELECT a.id, a.item_key, i.name AS item_name, i.version AS item_version, a.contour,
       a.kind, a.severity, a.title, a.url, a.reason, a.installed_version,
       a.candidate_version, a.raw_item_id, a.published_at
FROM mod_stack_alerts AS a
JOIN mod_stack_items AS i ON i.item_key = a.item_key
ORDER BY CASE a.severity WHEN 'act' THEN 0 WHEN 'plan' THEN 1 ELSE 2 END,
         COALESCE(a.published_at, '') DESC, a.id ASC
"""


def _parse_time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Expected UTC timestamp")
    return parse_utc(value)


def _required_time(value: object) -> datetime:
    parsed = _parse_time(value)
    if parsed is None:
        raise ValueError("Missing UTC timestamp")
    return parsed


def _str_list(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise ValueError(f"Expected JSON list in {field_name}")
    parsed: object = json.loads(value)
    if not isinstance(parsed, list):
        raise ValueError(f"Expected JSON list in {field_name}")
    return tuple(str(item) for item in parsed)


def _source_tags(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        return ()
    try:
        parsed: object = json.loads(value)
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item) for item in parsed)


class StackRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def replace_inventory(self, items: Sequence[StackItem], *, now: datetime) -> None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_stack_alerts")
            conn.execute("DELETE FROM mod_stack_items")
            for item in items:
                conn.execute(
                    "INSERT INTO mod_stack_items ("
                    "item_key, contour, name, version, track_json, aliases_json, eol_product, "
                    "source_file, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.item_key,
                        item.contour,
                        item.name,
                        item.version,
                        json.dumps(list(item.track), ensure_ascii=False, separators=(",", ":")),
                        json.dumps(list(item.aliases), ensure_ascii=False, separators=(",", ":")),
                        item.eol_product,
                        item.source_file,
                        now_s,
                    ),
                )

    def clear_derived(self) -> None:
        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_stack_alerts")

    def load_inventory(self) -> list[StackItem]:
        with self._db.read() as conn:
            rows = conn.execute("SELECT * FROM mod_stack_items ORDER BY item_key ASC").fetchall()
        return [
            StackItem(
                item_key=str(row["item_key"]),
                contour=str(row["contour"]),
                name=str(row["name"]),
                version=str(row["version"]) if row["version"] is not None else None,
                track=_str_list(row["track_json"], "track_json"),
                aliases=_str_list(row["aliases_json"], "aliases_json"),
                eol_product=str(row["eol_product"]) if row["eol_product"] is not None else None,
                source_file=str(row["source_file"]),
            )
            for row in rows
        ]

    def load_recent_raw_items(self, *, cutoff: datetime) -> list[RawCandidate]:
        with self._db.read() as conn:
            rows = conn.execute(RAW_QUERY, (format_utc(cutoff),)).fetchall()
        candidates: list[RawCandidate] = []
        for row in rows:
            published = _parse_time(row["published_at"])
            first_seen = _required_time(row["first_seen_at"])
            candidates.append(
                RawCandidate(
                    id=int(row["id"]),
                    source_id=str(row["source_id"]),
                    adapter=str(row["adapter"]),
                    tags=_source_tags(row["tags_json"]),
                    title=str(row["title"] or ""),
                    summary=str(row["summary"] or ""),
                    url=str(row["url"]) if row["url"] is not None else None,
                    effective_at=published if published is not None else first_seen,
                    published_at=published,
                )
            )
        return candidates

    def replace_alerts(self, alerts: Sequence[StackAlert], *, now: datetime) -> None:
        now_s = format_utc(now)
        with self._db.write() as conn:
            conn.execute("DELETE FROM mod_stack_alerts")
            rows = [
                (
                    index,
                    alert.item_key,
                    alert.contour,
                    alert.kind,
                    alert.severity,
                    alert.title,
                    alert.url,
                    alert.reason,
                    alert.installed_version,
                    alert.candidate_version,
                    alert.raw_item_id,
                    format_utc(alert.published_at) if alert.published_at is not None else None,
                    now_s,
                )
                for index, alert in enumerate(alerts, start=1)
            ]
            conn.executemany(
                "INSERT INTO mod_stack_alerts ("
                "id, item_key, contour, kind, severity, title, url, reason, installed_version, "
                "candidate_version, raw_item_id, published_at, detected_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def load_summary(self) -> StackSummary:
        inventory = self.load_inventory()
        with self._db.read() as conn:
            rows = conn.execute(ALERT_SUMMARY_QUERY).fetchall()
        alerts: list[StackAlertRow] = []
        severity_counts: Counter[str] = Counter()
        kind_counts: Counter[str] = Counter()
        for row in rows:
            severity = str(row["severity"])
            kind = str(row["kind"])
            severity_counts[severity] += 1
            kind_counts[kind] += 1
            alerts.append(
                StackAlertRow(
                    id=int(row["id"]),
                    item_key=str(row["item_key"]),
                    item_name=str(row["item_name"]),
                    item_version=(
                        str(row["item_version"]) if row["item_version"] is not None else None
                    ),
                    contour=str(row["contour"]),
                    kind=kind,
                    severity=severity,
                    title=str(row["title"]),
                    url=str(row["url"]) if row["url"] is not None else None,
                    reason=str(row["reason"]),
                    installed_version=(
                        str(row["installed_version"])
                        if row["installed_version"] is not None
                        else None
                    ),
                    candidate_version=(
                        str(row["candidate_version"])
                        if row["candidate_version"] is not None
                        else None
                    ),
                    raw_item_id=(
                        int(row["raw_item_id"]) if row["raw_item_id"] is not None else None
                    ),
                    published_at=_parse_time(row["published_at"]),
                )
            )
        return StackSummary(
            inventory_count=len(inventory),
            severity_counts=dict(severity_counts),
            kind_counts=dict(kind_counts),
            inventory=tuple(inventory),
            alerts=tuple(alerts),
        )


def is_stack_tables_missing(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "no such table" in message or "no such view" in message
