from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from radar.core.contracts import RawEntry
from radar.core.db import Database
from radar.core.repositories.raw_items import RawItemsRepo, UpsertStats, envelope_for_entry
from radar.core.timeutil import format_utc

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)


def _add_source(db: Database, source_id: str = "src") -> None:
    now_s = format_utc(T0)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO sources (id, title, adapter, endpoint, poll_interval_seconds, "
            "tags_json, options_json, enabled, cursor_json, consecutive_failures, status, "
            "created_at, updated_at) VALUES (?, ?, 'rss', ?, 1800, '[]', '{}', 1, '{}', 0, "
            "'ok', ?, ?)",
            (source_id, "Source", "https://example.com/feed", now_s, now_s),
        )


def _entry(
    external_id: str = "e1",
    *,
    title: str = "Title one",
    summary: str | None = "Summary",
    url: str | None = "https://example.com/1",
    payload: dict[str, object] | None = None,
    published_at: datetime | None = None,
) -> RawEntry:
    return RawEntry(
        external_id=external_id,
        url=url,
        title=title,
        summary=summary,
        author="Alice",
        published_at=published_at,
        payload=payload if payload is not None else {"id": external_id, "title": title},
    )


def _raw_rows(db: Database) -> dict[str, object]:
    with db.read() as conn:
        rows = conn.execute("SELECT * FROM raw_items").fetchall()
    return {str(row["external_id"]): row for row in rows}


def test_upsert_insert_unchanged_update_and_revision(database: Database) -> None:
    _add_source(database)
    repo = RawItemsRepo(database)
    entries = [_entry("e1"), _entry("e2", title="Title two", url="https://example.com/2")]

    stats = repo.upsert_entries("src", entries, now=T0)
    assert stats == UpsertStats(inserted=2, updated=0, unchanged=0)
    rows = _raw_rows(database)
    row = rows["e1"]
    assert row["revision"] == 1
    assert row["first_seen_at"] == format_utc(T0)
    assert row["last_seen_at"] == format_utc(T0)
    assert row["content_changed_at"] is None
    assert row["payload_hash"] == envelope_for_entry(entries[0])[1]
    assert repo.known_external_ids("src") == frozenset({"e1", "e2"})

    # The same envelope again: only last_seen_at changes.
    later = T0 + timedelta(minutes=30)
    stats = repo.upsert_entries("src", entries, now=later)
    assert stats == UpsertStats(inserted=0, updated=0, unchanged=2)
    row = _raw_rows(database)["e1"]
    assert row["revision"] == 1
    assert row["first_seen_at"] == format_utc(T0)
    assert row["last_seen_at"] == format_utc(later)
    assert row["content_changed_at"] is None

    # Source changed the record: revision bumps, content_changed_at is set.
    changed = [_entry("e1", title="Completely renamed")]
    stats = repo.upsert_entries("src", changed, now=later)
    assert stats == UpsertStats(inserted=0, updated=1, unchanged=0)
    row = _raw_rows(database)["e1"]
    assert row["revision"] == 2
    assert row["title"] == "Completely renamed"
    assert row["content_changed_at"] == format_utc(later)
    assert row["first_seen_at"] == format_utc(T0)
    assert row["last_seen_at"] == format_utc(later)

    # FTS trigger keeps up with the in-place update.
    with database.read() as conn:
        old_match = conn.execute(
            "SELECT rowid FROM raw_items_fts WHERE raw_items_fts MATCH 'one'"
        ).fetchall()
        new_match = conn.execute(
            "SELECT rowid FROM raw_items_fts WHERE raw_items_fts MATCH 'renamed'"
        ).fetchall()
    assert old_match == []
    assert len(new_match) == 1


def test_fts_sees_updated_title_token(database: Database) -> None:
    _add_source(database)
    repo = RawItemsRepo(database)
    repo.upsert_entries("src", [_entry("e1", title="Proxmox update")], now=T0)
    repo.upsert_entries("src", [_entry("e1", title="Kubernetes release")], now=T0)

    with database.read() as conn:
        prox = conn.execute(
            "SELECT rowid FROM raw_items_fts WHERE raw_items_fts MATCH 'proxmox'"
        ).fetchall()
        kube = conn.execute(
            "SELECT rowid FROM raw_items_fts WHERE raw_items_fts MATCH 'kubernetes'"
        ).fetchall()
    assert prox == []
    assert len(kube) == 1


def test_published_at_is_stored_as_utc(database: Database) -> None:
    _add_source(database)
    msk = timezone(timedelta(hours=3))
    repo = RawItemsRepo(database)
    entry = _entry("e1", published_at=datetime(2026, 12, 20, 10, 0, 0, tzinfo=msk))
    repo.upsert_entries("src", [entry], now=T0)
    row = _raw_rows(database)["e1"]
    assert row["published_at"] == "2026-12-20T07:00:00.000000Z"
    assert '"published_at":"2026-12-20T07:00:00.000000Z"' in row["raw_payload"]


def test_envelope_hash_changes_with_any_field() -> None:
    base = _entry("e1")
    _, base_hash = envelope_for_entry(base)
    variations = [
        _entry("e1", title="Other"),
        _entry("e1", summary="Other summary"),
        _entry("e1", url="https://example.com/other"),
        _entry("e1", payload={"id": "e1", "title": "Title one", "extra": 1}),
        _entry("e1", published_at=T0),
    ]
    hashes = {envelope_for_entry(entry)[1] for entry in variations}
    assert len(hashes) == len(variations)
    assert base_hash not in hashes


def test_naive_published_at_rejected_and_batch_rolls_back(database: Database) -> None:
    _add_source(database)
    repo = RawItemsRepo(database)
    good = _entry("good")
    bad = _entry("bad", published_at=datetime(2026, 12, 20, 7, 0, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        repo.upsert_entries("src", [good, bad], now=T0)
    assert _raw_rows(database) == {}


def test_known_external_ids_are_scoped_by_source(database: Database) -> None:
    _add_source(database, "one")
    _add_source(database, "two")
    repo = RawItemsRepo(database)
    repo.upsert_entries("one", [_entry("a"), _entry("b")], now=T0)
    repo.upsert_entries("two", [_entry("c")], now=T0)
    assert repo.known_external_ids("one") == frozenset({"a", "b"})
    assert repo.known_external_ids("two") == frozenset({"c"})
    assert repo.known_external_ids("missing") == frozenset()
