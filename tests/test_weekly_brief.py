from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from radar.core.collect.sync import sync_sources
from radar.core.config import Settings
from radar.core.contracts import RawEntry
from radar.core.db import Database
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.migrations import apply_pending
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.timeutil import format_utc
from radar.core.vault.formatter import VaultFormatter
from radar.modules.brief import build as build_brief
from radar.modules.feedback import build as build_feedback
from radar.modules.processing import build as build_processing
from radar.modules.stack import build as build_stack
from radar.modules.stack.models import StackAlert, StackItem
from radar.modules.stack.repository import StackRepo
from tests.helpers import FakeClock, StubHttpClient

# Sunday 2026-12-27 07:00 Europe/Moscow == 04:00 UTC (ISO week 2026-W52)
T_SUNDAY = datetime(2026, 12, 27, 4, 0, 0, tzinfo=UTC)


@pytest.fixture
def weekly_module():  # type: ignore[no-untyped-def]
    return build_brief(
        {
            "weekly_stories_limit": 5,
            "weekly_topics_limit": 5,
            "weekly_stack_limit": 5,
            "weekly_feedback_limit": 10,
        }
    )


@pytest.fixture
def weekly_db(database: Database) -> Database:
    for module in (
        build_processing({}),
        build_brief({}),
        build_stack({}),
        build_feedback({}),
    ):
        assert module.migrations_dir is not None
        apply_pending(
            database,
            module.migrations_dir,
            scope=f"module:{module.name}",
        )
    return database


def _seed_source(settings: Settings, db: Database, tmp_path: Path) -> Settings:
    source = {
        "id": "src",
        "title": "Test source",
        "adapter": "rss",
        "endpoint": "https://example.com/feed",
        "poll_interval": "30m",
        "tags": ["ai"],
        "enabled": True,
    }
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "sources": [source]}), encoding="utf-8")
    cfg = settings.model_copy(update={"sources_file": path})
    sync_sources(cfg, db, now=T_SUNDAY)
    return cfg


def _seed_processing(
    db: Database,
    *,
    story_id: int,
    title: str,
    url: str,
    topic_id: str,
    topic_label: str,
    contour: str,
    score: float,
    published_at: datetime,
) -> None:
    RawItemsRepo(db).upsert_entries(
        "src",
        [
            RawEntry(
                external_id=f"wk-{story_id}",
                url=url,
                title=title,
                summary="This is a meaningful weekly summary sentence.",
                author=None,
                published_at=published_at,
                payload={"id": story_id},
            )
        ],
        now=published_at,
    )
    with db.read() as conn:
        row = conn.execute(
            "SELECT id FROM raw_items WHERE source_id = 'src' AND external_id = ?",
            (f"wk-{story_id}",),
        ).fetchone()
    assert row is not None
    raw_id = int(row["id"])
    seen = format_utc(published_at)
    now = format_utc(T_SUNDAY)
    with db.write() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO mod_processing_topics "
            "(topic_id, label, contour, updated_at) VALUES (?, ?, ?, ?)",
            (topic_id, topic_label, contour, now),
        )
        conn.execute(
            "INSERT INTO mod_processing_documents ("
            "raw_item_id, source_id, processed_revision, processed_at, effective_at, "
            "published_at, title_clean, clean_text, language, canonical_url, url_hash, "
            "title_hash, content_hash) VALUES (?, 'src', 1, ?, ?, ?, ?, ?, 'en', ?, ?, ?, ?)",
            (
                raw_id,
                now,
                seen,
                seen,
                title,
                "This is a meaningful weekly summary sentence.",
                url,
                f"url-{story_id}",
                f"title-{story_id}",
                f"content-{story_id}",
            ),
        )
        conn.execute(
            "INSERT INTO mod_processing_stories ("
            "id, story_key, state, title, primary_raw_item_id, primary_topic_id, contour, "
            "language, first_seen_at, last_seen_at, item_count, unique_item_count, "
            "duplicate_count, source_count, score, velocity, score_breakdown_json, "
            "created_at, updated_at"
            ") VALUES (?, ?, 'active', ?, ?, ?, ?, 'en', ?, ?, 2, 2, 0, 2, ?, 0.1, '{}', ?, ?)",
            (
                story_id,
                f"story-key-{story_id}",
                title,
                raw_id,
                topic_id,
                contour,
                seen,
                seen,
                score,
                now,
                now,
            ),
        )


def _context(settings: Settings, db: Database, module: Any) -> RuntimeJobContext:
    assert module.templates_dir is not None
    return RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=FakeClock(T_SUNDAY),
        db=db,
        http=StubHttpClient(),
        vault=VaultFormatter(
            settings,
            db,
            extra_template_dirs={"brief": module.templates_dir},
        ),
        log=get_logger("test.weekly"),
    )


async def _run_weekly(module: Any, ctx: RuntimeJobContext) -> None:
    handler = next(spec for spec in module.handlers if spec.type == "brief.weekly")
    await handler.run(ctx, handler.payload_model.model_validate({}))


def _insert_topic_day(
    db: Database,
    *,
    topic_id: str,
    day: str,
    mentions: int,
    sources: int = 1,
) -> None:
    with db.write() as conn:
        conn.execute(
            "INSERT INTO mod_processing_topic_daily "
            "(topic_id, day, mentions, distinct_sources) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(topic_id, day) DO UPDATE SET mentions = excluded.mentions, "
            "distinct_sources = excluded.distinct_sources",
            (topic_id, day, mentions, sources),
        )


def _insert_reaction(
    db: Database,
    *,
    note_path: str,
    item_ref: str,
    tag: str,
    title: str,
    url: str,
    source_id: str,
    topic_id: str,
) -> None:
    with db.write() as conn:
        conn.execute(
            "INSERT INTO mod_feedback_reactions ("
            "note_path, item_ref, tag, kind, story_key, story_id, title, url, source_id, "
            "topic_id, contour, updated_at"
            ") VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, 'ai', ?)",
            (
                note_path,
                item_ref,
                tag,
                tag,
                item_ref,
                title,
                url,
                source_id,
                topic_id,
                format_utc(T_SUNDAY),
            ),
        )


async def test_weekly_brief_builds_all_sections_and_is_write_once(
    settings: Settings,
    weekly_db: Database,
    weekly_module: Any,
    tmp_path: Path,
) -> None:
    cfg = _seed_source(settings, weekly_db, tmp_path)
    _seed_processing(
        weekly_db,
        story_id=100,
        title="OpenAI releases GPT-5.1 with stronger reasoning",
        url="https://example.com/gpt51",
        topic_id="ai-models",
        topic_label="Модели и релизы AI",
        contour="ai",
        score=81.0,
        published_at=T_SUNDAY - timedelta(days=2),
    )
    with weekly_db.write() as conn:
        for topic_id, label, contour in (
            ("ai-models", "Модели и релизы AI", "ai"),
            ("windows-server", "Windows Server и инфраструктура", "windows-corp"),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO mod_processing_topics "
                "(topic_id, label, contour, updated_at) VALUES (?, ?, ?, ?)",
                (topic_id, label, contour, format_utc(T_SUNDAY)),
            )
    # Topic ai-models: previous week 2 mentions, current week 6 => +4.
    _insert_topic_day(weekly_db, topic_id="ai-models", day="2026-12-15", mentions=2)
    for day in ("2026-12-21", "2026-12-22", "2026-12-23"):
        _insert_topic_day(weekly_db, topic_id="ai-models", day=day, mentions=2, sources=2)
    # Topic windows-server: previous week 3, current 1 => -2.
    _insert_topic_day(weekly_db, topic_id="windows-server", day="2026-12-16", mentions=3)
    _insert_topic_day(weekly_db, topic_id="windows-server", day="2026-12-24", mentions=1)

    stack_repo = StackRepo(weekly_db)
    stack_repo.replace_inventory(
        [
            StackItem(
                item_key="homelab:proxmox-ve",
                contour="homelab",
                name="Proxmox VE",
                version="9.3.1",
                track=("releases", "eol", "regressions"),
                aliases=(),
                eol_product=None,
                source_file="_stack-homelab.md",
            )
        ],
        now=T_SUNDAY,
    )
    stack_repo.replace_alerts(
        [
            StackAlert(
                item_key="homelab:proxmox-ve",
                contour="homelab",
                kind="regression",
                severity="act",
                title="Proxmox VE kernel regression",
                url="https://forum.proxmox.com/threads/regression",
                reason="возможная регрессия или известная проблема",
                installed_version="9.3.1",
                candidate_version=None,
                raw_item_id=None,
                published_at=T_SUNDAY - timedelta(days=1),
            )
        ],
        now=T_SUNDAY,
    )
    _insert_reaction(
        weekly_db,
        note_path="2026-12-22.md",
        item_ref="key-ai",
        tag="up",
        title="OpenAI releases GPT-5.1",
        url="https://example.com/gpt51",
        source_id="src",
        topic_id="ai-models",
    )
    _insert_reaction(
        weekly_db,
        note_path="2026-12-23.md",
        item_ref="key-noise",
        tag="noise",
        title="Noisy story",
        url="https://example.com/noise",
        source_id="src",
        topic_id="windows-server",
    )

    ctx = _context(cfg, weekly_db, weekly_module)
    await _run_weekly(weekly_module, ctx)
    target = cfg.vault_root / "reviews" / "2026-W52.md"
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert text.startswith("---\ntype: radar-weekly\ngenerator: brief\nowner: module:brief\n")
    assert "# 🗓️ Радар · Итоги недели 2026-W52" in text
    assert "21 декабря 2026 — 27 декабря 2026" in text
    assert "## 📌 Главное за неделю" in text
    assert "[OpenAI releases GPT-5.1 with stronger reasoning](<https://example.com/gpt51>)" in text
    assert "## 📈 Темы: выросли" in text
    assert "**Модели и релизы AI** — 6 упоминаний (было 2, +4)" in text
    assert "## 📉 Темы: затихли" in text
    assert "**Windows Server и инфраструктура** — 1 упоминание (было 3, -2)" in text
    assert "## 🧱 Мой стек" in text
    assert (
        "🔴 [Proxmox VE kernel regression](<https://forum.proxmox.com/threads/regression>)" in text
    )
    assert "## 🤔 Обратная связь" in text
    assert "up: 1 · noise: 1 · follow: 0" in text
    assert "✅ [OpenAI releases GPT-5.1](<https://example.com/gpt51>)" in text
    assert "🔇 [Noisy story](<https://example.com/noise>)" in text
    assert "\n- " in text
    with weekly_db.read() as conn:
        artifact = conn.execute(
            "SELECT owner, kind, template FROM artifacts WHERE path = ?",
            ("reviews/2026-W52.md",),
        ).fetchone()
    assert artifact is not None
    assert artifact["owner"] == "module:brief"
    assert artifact["kind"] == "note"
    assert artifact["template"] == "brief:weekly.md.j2"

    # Second run is a no-op.
    await _run_weekly(weekly_module, ctx)
    assert target.read_text(encoding="utf-8") == text


async def test_weekly_brief_empty_week(
    settings: Settings,
    weekly_module: Any,
    tmp_path: Path,
) -> None:
    # Only brief migration is needed for an empty universe.
    settings.ensure_data_dirs()
    db = Database(settings.data_dir / "empty-week.db")
    core_migrations = Path(__file__).resolve().parents[1] / "migrations" / "core"
    apply_pending(db, core_migrations, scope="core")
    apply_pending(
        db,
        Path(__file__).resolve().parents[1] / "src/radar/modules/brief/migrations",
        scope="module:brief",
    )
    ctx = _context(settings, db, weekly_module)
    await _run_weekly(weekly_module, ctx)
    text = (settings.vault_root / "reviews" / "2026-W52.md").read_text(encoding="utf-8")
    assert "# 🗓️ Радар · Итоги недели 2026-W52" in text
    assert "За неделю пока нет данных для обзора." in text
    assert "## 📌 Главное за неделю" not in text
    assert "## 🤔 Обратная связь" not in text
    # tmp_path is part of the fixture API; keep it intentionally unused.
    assert tmp_path.is_dir()
    # silence linter about unused sqlite3 import in some environments
    assert sqlite3.sqlite_version
