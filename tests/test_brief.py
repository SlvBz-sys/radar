from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from radar.bootstrap import load_modules
from radar.core.collect.sync import sync_sources
from radar.core.config import Settings
from radar.core.contracts import RawEntry
from radar.core.db import Database
from radar.core.errors import ConfigError, PermanentJobError
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.migrations import apply_pending
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.runtime import build_registry
from radar.core.scheduler.seeding import seed_schedules
from radar.core.timeutil import format_utc
from radar.core.vault.formatter import VaultFormatter
from radar.modules.brief import build as build_brief
from radar.modules.brief.config import BriefConfig
from radar.modules.brief.repository import BriefStory
from radar.modules.brief.selection import (
    build_brief_content,
    escape_markdown_text,
    format_russian_date,
    make_excerpt,
)
from radar.modules.processing import build as build_processing
from radar.modules.stack import build as build_stack
from radar.modules.stack.models import StackAlert, StackItem
from radar.modules.stack.repository import StackRepo
from tests.helpers import FakeClock, StubHttpClient

# Monday 2026-12-21 07:00 Europe/Moscow == 04:00 UTC
T0 = datetime(2026, 12, 21, 4, 0, 0, tzinfo=UTC)


@pytest.fixture
def brief_module():  # type: ignore[no-untyped-def]
    return build_brief(
        {
            "lookback_hours": 24,
            "ai_limit": 3,
            "contour_limit": 2,
            "weak_signal_limit": 2,
            "weak_signal_min_trend": 55.0,
            "weak_signal_max_sources": 2,
            "patches_limit": 5,
            "excerpt_chars": 160,
        }
    )


@pytest.fixture
def brief_db(database: Database) -> Database:
    proc_module = build_processing({})
    assert proc_module.migrations_dir is not None
    apply_pending(database, proc_module.migrations_dir, scope="module:processing")
    brief_module = build_brief({})
    assert brief_module.migrations_dir is not None
    apply_pending(database, brief_module.migrations_dir, scope="module:brief")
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
    sync_sources(cfg, db, now=T0)
    return cfg


def _ensure_topic(db: Database, topic_id: str, label: str, contour: str, trend: float) -> None:
    with db.write() as conn:
        conn.execute(
            "INSERT INTO mod_processing_topics (topic_id, label, contour, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(topic_id) DO UPDATE SET "
            "label = excluded.label, contour = excluded.contour",
            (topic_id, label, contour, format_utc(T0)),
        )
        conn.execute(
            "INSERT INTO mod_processing_topic_scores ("
            "topic_id, computed_at, mentions_24h, mentions_prev_24h, distinct_sources_24h, "
            "baseline_mean, baseline_std, zscore, velocity, acceleration, trend_score"
            ") VALUES (?, ?, 2, 1, 2, 1.0, 0.5, 1.5, 0.1, 0.5, ?) "
            "ON CONFLICT(topic_id) DO UPDATE SET trend_score = excluded.trend_score",
            (topic_id, format_utc(T0), trend),
        )


def _add_story(
    db: Database,
    settings: Settings,
    *,
    story_id: int,
    title: str,
    text: str,
    url: str | None,
    contour: str,
    topic_id: str,
    topic_label: str,
    score: float,
    source_count: int = 1,
    trend: float = 50.0,
    last_seen: datetime | None = None,
    duplicates: int = 0,
) -> int:
    seen = last_seen if last_seen is not None else T0 - timedelta(hours=1)
    RawItemsRepo(db).upsert_entries(
        "src",
        [
            RawEntry(
                external_id=f"e{story_id}",
                url=url,
                title=title,
                summary=text,
                author=None,
                published_at=seen,
                payload={"id": story_id},
            )
        ],
        now=seen,
    )
    with db.read() as conn:
        raw_row = conn.execute(
            "SELECT id FROM raw_items WHERE source_id = 'src' AND external_id = ?",
            (f"e{story_id}",),
        ).fetchone()
    assert raw_row is not None
    raw_id = int(raw_row["id"])
    _ensure_topic(db, topic_id, topic_label, contour, trend)
    seen_s = format_utc(seen)
    now_s = format_utc(T0)
    with db.write() as conn:
        conn.execute(
            "INSERT INTO mod_processing_documents ("
            "raw_item_id, source_id, processed_revision, processed_at, effective_at, "
            "published_at, title_clean, clean_text, language, canonical_url, url_hash, "
            "title_hash, content_hash) VALUES (?, 'src', 1, ?, ?, ?, ?, ?, 'en', ?, ?, ?, ?)",
            (
                raw_id,
                now_s,
                seen_s,
                seen_s,
                title,
                text,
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
            ") VALUES (?, ?, 'active', ?, ?, ?, ?, 'en', ?, ?, ?, ?, ?, ?, ?, 0.1, '{}', ?, ?)",
            (
                story_id,
                f"key-{story_id}",
                title,
                raw_id,
                topic_id,
                contour,
                seen_s,
                seen_s,
                source_count + duplicates,
                source_count,
                duplicates,
                source_count,
                score,
                now_s,
                now_s,
            ),
        )
    return raw_id


def _context(
    settings: Settings,
    db: Database,
    module: Any,
    *,
    clock: FakeClock | None = None,
    extra_templates: dict[str, Path] | None = None,
) -> RuntimeJobContext:
    assert module.templates_dir is not None
    dirs = {"brief": module.templates_dir}
    if extra_templates:
        dirs.update(extra_templates)
    vault = VaultFormatter(settings, db, extra_template_dirs=dirs)
    return RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=clock if clock is not None else FakeClock(T0),
        db=db,
        http=StubHttpClient(),
        vault=vault,
        log=get_logger("test.brief"),
    )


async def _run(module: Any, ctx: RuntimeJobContext, payload: dict[str, Any] | None = None) -> None:
    handler = module.handlers[0]
    model = handler.payload_model.model_validate(payload or {})
    await handler.run(ctx, model)


def _story(
    story_id: int,
    *,
    title: str,
    contour: str | None,
    topic_id: str | None,
    topic_label: str | None,
    score: float,
    source_count: int = 1,
    trend: float = 0.0,
    text: str = "Excerpt text for the story",
    url: str | None = "https://example.com/story",
    last_seen: datetime | None = None,
    duplicates: int = 0,
) -> BriefStory:
    seen = last_seen if last_seen is not None else T0 - timedelta(hours=1)
    return BriefStory(
        story_id=story_id,
        story_key=f"key-{story_id}",
        title=title,
        url=url,
        source_id="src",
        topic_id=topic_id,
        topic_label=topic_label,
        contour=contour,
        language="en",
        first_seen_at=seen,
        last_seen_at=seen,
        item_count=source_count + duplicates,
        unique_item_count=source_count,
        duplicate_count=duplicates,
        source_count=source_count,
        score=score,
        velocity=0.1,
        primary_text=text,
        topic_trend_score=trend,
        topic_zscore=1.0,
        topic_acceleration=0.5,
    )


def test_brief_config_defaults_validation_and_module_contract() -> None:
    cfg = BriefConfig()
    assert cfg.cron == "0 7 * * *"
    assert cfg.timezone == "Europe/Moscow"
    assert cfg.lookback_hours == 24
    assert cfg.ai_limit == 3
    assert cfg.contour_limit == 4
    assert cfg.weak_signal_limit == 2
    assert cfg.weak_signal_min_trend == 55.0
    assert cfg.weak_signal_max_sources == 2
    assert cfg.patches_limit == 5
    assert cfg.excerpt_chars == 180
    assert cfg.patch_topics == ["patches"]
    assert len(cfg.contour_by_weekday) == 7
    assert cfg.contour_by_weekday[0] == "homelab"
    assert cfg.contour_by_weekday[2] == "windows-corp"

    for bad in (
        {"unknown": 1},
        {"cron": "not a cron"},
        {"cron": "0 7 * * * *"},
        {"timezone": "Mars/Phobos"},
        {"lookback_hours": 0},
        {"ai_limit": -1},
        {"contour_by_weekday": ["homelab"]},
        {"patch_topics": []},
    ):
        with pytest.raises(ConfigError, match="Invalid brief config"):
            build_brief(bad)
        with pytest.raises(ValidationError):
            BriefConfig.model_validate(bad)

    module = build_brief({"cron": "30 6 * * 1-5", "timezone": "UTC"})
    assert module.name == "brief"
    assert module.migrations_dir is not None
    assert (module.migrations_dir / "0001_brief_items.sql").is_file()
    assert module.templates_dir is not None and (module.templates_dir / "daily.md.j2").is_file()
    assert len(module.handlers) == 2
    handlers = {spec.type: spec for spec in module.handlers}
    assert set(handlers) == {"brief.daily", "brief.weekly"}
    handler = handlers["brief.daily"]
    assert handler.concurrency_group == "default"
    assert handler.timeout_seconds == 300
    with pytest.raises(ValidationError):
        handler.payload_model.model_validate({"date": "2026-12-21"})
    weekly_handler = handlers["brief.weekly"]
    assert weekly_handler.concurrency_group == "default"
    with pytest.raises(ValidationError):
        weekly_handler.payload_model.model_validate({"week": "2026-W52"})
    assert len(module.schedules) == 2
    schedules = {spec.id: spec for spec in module.schedules}
    assert set(schedules) == {"brief.daily", "brief.weekly"}
    schedule = schedules["brief.daily"]
    assert schedule.job_type == "brief.daily"
    assert schedule.kind == "cron"
    assert schedule.cron == "30 6 * * 1-5"
    assert schedule.timezone == "UTC"
    assert schedule.misfire_policy == "coalesce"
    assert schedule.grace_seconds == 3600
    weekly_schedule = schedules["brief.weekly"]
    assert weekly_schedule.job_type == "brief.weekly"
    assert weekly_schedule.kind == "cron"
    assert weekly_schedule.cron == "0 7 * * 0"
    assert weekly_schedule.timezone == "UTC"
    assert weekly_schedule.grace_seconds == 3600


def test_brief_selection_sections_limits_and_rotation() -> None:
    cfg = BriefConfig(
        ai_limit=2,
        contour_limit=1,
        weak_signal_limit=1,
        weak_signal_min_trend=55.0,
        weak_signal_max_sources=2,
        patches_limit=2,
        excerpt_chars=50,
    )
    stories = [
        _story(
            1,
            title="AI top story",
            contour="ai",
            topic_id="ai-models",
            topic_label="Модели AI",
            score=80,
            source_count=3,
            trend=70,
            text="OpenAI released a new model with stronger reasoning capabilities for developers.",
            url="https://example.com/ai?q=a b",
        ),
        _story(
            2,
            title="AI second story",
            contour="ai",
            topic_id="ai-research",
            topic_label="Исследования AI",
            score=70,
            source_count=2,
            trend=40,
            url=None,
            text="Research benchmark.",
        ),
        _story(
            3,
            title="AI third story",
            contour="ai",
            topic_id="ai-tools",
            topic_label="AI-инструменты",
            score=60,
            url="https://example.com/ai3",
        ),
        _story(
            4,
            title="Proxmox top",
            contour="homelab",
            topic_id="proxmox-virtualization",
            topic_label="Proxmox",
            score=75,
            source_count=2,
            trend=60,
            url="https://example.com/proxmox",
        ),
        _story(
            5,
            title="Proxmox second",
            contour="homelab",
            topic_id="proxmox-virtualization",
            topic_label="Proxmox",
            score=65,
            url="https://example.com/proxmox2",
        ),
        _story(
            6,
            title="Weak emerging story",
            contour="devops",
            topic_id="dev-tools",
            topic_label="Инструменты",
            score=45,
            source_count=1,
            trend=80,
            url="https://example.com/weak",
        ),
        _story(
            7,
            title="Weak too many sources",
            contour="devops",
            topic_id="dev-tools",
            topic_label="Инструменты",
            score=44,
            source_count=3,
            trend=90,
            url="https://example.com/weak2",
        ),
        _story(
            8,
            title="Patch [critical] *fix*",
            contour="patches",
            topic_id="patches",
            topic_label="Патчи",
            score=50,
            trend=80,
            url="https://example.com/patch1",
        ),
        _story(
            9,
            title="Patch two",
            contour="patches",
            topic_id="patches",
            topic_label="Патчи",
            score=40,
            trend=80,
            url="https://example.com/patch2",
        ),
        _story(
            10,
            title="Patch three",
            contour="patches",
            topic_id="patches",
            topic_label="Патчи",
            score=30,
            trend=80,
            url="https://example.com/patch3",
        ),
    ]
    content = build_brief_content(stories, now=T0, config=cfg)
    assert content.date_iso == "2026-12-21"
    assert content.title_date == "21 декабря 2026"
    assert [item.story_id for item in content.ai] == [1, 2]
    assert content.ai[0].link_md == "[AI top story](<https://example.com/ai?q=a%20b>)"
    assert content.ai[0].excerpt.endswith("…")
    assert "3 источника" in content.ai[0].meta
    assert "тема «Модели AI»" in content.ai[0].meta
    assert "тренд темы 70" in content.ai[0].meta
    assert content.ai[1].link_md == "**AI second story**"
    assert content.contour_id == "homelab"
    assert content.contour_label == "Homelab / Linux"
    assert content.contour_icon == "🏠"
    assert [item.story_id for item in content.contour_items] == [4]
    assert [item.story_id for item in content.weak_signal] == [6]
    assert "тренд темы 80" in content.weak_signal[0].meta
    assert "1 источник" in content.weak_signal[0].meta
    assert content.patches == (
        "[Patch \\[critical\\] \\*fix\\*](<https://example.com/patch1>)",
        "[Patch two](<https://example.com/patch2>)",
    )
    assert content.has_content is True

    # Wednesday rotates the contour to windows-corp.
    wednesday = T0 + timedelta(days=2)
    content_wed = build_brief_content(stories, now=wednesday, config=cfg)
    assert content_wed.date_iso == "2026-12-23"
    assert content_wed.contour_id == "windows-corp"
    assert content_wed.contour_items == ()
    # Sections are independent: patch links still render and weak signal still picked.
    assert content_wed.patches

    empty = build_brief_content([], now=T0, config=cfg)
    assert empty.has_content is False
    assert empty.ai == () and empty.contour_items == () and empty.weak_signal == ()
    assert empty.patches == ()


def test_brief_selection_uses_feedback_weights() -> None:
    cfg = BriefConfig(ai_limit=1)
    stories = [
        _story(
            1,
            title="Story A",
            contour="ai",
            topic_id="ai-models",
            topic_label="Модели",
            score=80.0,
            url="https://example.com/a",
        ),
        _story(
            2,
            title="Story B",
            contour="ai",
            topic_id="ai-tools",
            topic_label="Инструменты",
            score=70.0,
            url="https://example.com/b",
        ),
    ]
    default = build_brief_content(stories, now=T0, config=cfg)
    assert [item.story_id for item in default.ai] == [1]
    weighted = build_brief_content(
        stories,
        now=T0,
        config=cfg,
        topic_weights={"ai-models": 0.5, "ai-tools": 1.2},
        source_weights={"src": 1.0},
    )
    assert [item.story_id for item in weighted.ai] == [2]
    assert weighted.ai[0].title == "Story B"


def test_brief_text_helpers() -> None:
    text = "  Meaningful summary   with\nmultiple words  "
    assert make_excerpt(text, 100) == "Meaningful summary with multiple words"
    long = make_excerpt("word " * 50, 25)
    assert long.endswith("…")
    assert len(long) <= 26
    assert make_excerpt("", 50) == ""
    assert make_excerpt("Comments", 50) == ""
    assert make_excerpt("Short text", 50) == ""
    assert make_excerpt("This is a meaningful summary sentence", 50) == (
        "This is a meaningful summary sentence"
    )
    assert escape_markdown_text("[a]*b*_c_ `d` \\e") == "\\[a\\]\\*b\\*\\_c\\_ \\`d\\` \\\\e"
    assert format_russian_date(datetime(2026, 1, 5, tzinfo=UTC).date()) == "5 января 2026"
    assert format_russian_date(datetime(2026, 12, 21, tzinfo=UTC).date()) == "21 декабря 2026"


async def test_brief_handler_creates_note_and_is_write_once(
    settings: Settings,
    brief_db: Database,
    brief_module: Any,
    tmp_path: Path,
) -> None:
    cfg = _seed_source(settings, brief_db, tmp_path)
    _add_story(
        brief_db,
        cfg,
        story_id=10,
        title="OpenAI releases GPT-5 with reasoning",
        text="OpenAI announced GPT-5 with stronger reasoning and benchmark results.",
        url="https://example.com/gpt5",
        contour="ai",
        topic_id="ai-models",
        topic_label="Модели и релизы AI",
        score=80.0,
        source_count=2,
        trend=70.0,
        duplicates=1,
    )
    _add_story(
        brief_db,
        cfg,
        story_id=20,
        title="Proxmox VE 9.0 released with LXC features",
        text="Proxmox VE 9.0 brings new LXC features and ZFS fixes for homelab.",
        url="https://example.com/proxmox",
        contour="homelab",
        topic_id="proxmox-virtualization",
        topic_label="Proxmox и виртуализация",
        score=65.0,
        source_count=1,
        trend=60.0,
    )
    _add_story(
        brief_db,
        cfg,
        story_id=30,
        title="Dev tool emerging signal",
        text="A new developer tool is gaining attention in small communities.",
        url="https://example.com/devtool",
        contour="devops",
        topic_id="dev-tools",
        topic_label="Инструменты разработки",
        score=45.0,
        source_count=1,
        trend=85.0,
    )
    _add_story(
        brief_db,
        cfg,
        story_id=40,
        title="Ubuntu security update fixes OpenSSL vulnerability",
        text="Ubuntu released a security update for OpenSSL.",
        url="https://example.com/patch",
        contour="patches",
        topic_id="patches",
        topic_label="Патчи и безопасность",
        score=50.0,
        source_count=1,
        trend=30.0,
    )

    ctx = _context(cfg, brief_db, brief_module)
    await _run(brief_module, ctx)
    target = cfg.vault_root / "2026-12-21.md"
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert "type: radar-brief\ngenerator: brief\nowner: module:brief\ndate: " in text
    with brief_db.read() as conn:
        brief_items = conn.execute(
            "SELECT note_path, section, story_key, title, source_id, topic_id, contour "
            "FROM mod_brief_items ORDER BY id"
        ).fetchall()
    assert len(brief_items) == 3
    by_title = {str(row["title"]): row for row in brief_items}
    assert "OpenAI releases GPT-5 with reasoning" in by_title
    gpt_item = by_title["OpenAI releases GPT-5 with reasoning"]
    assert gpt_item["note_path"] == "2026-12-21.md"
    assert gpt_item["section"] == "ai"
    assert gpt_item["story_key"] == "key-10"
    assert gpt_item["source_id"] == "src"
    assert gpt_item["topic_id"] == "ai-models"
    assert gpt_item["contour"] == "ai"
    assert by_title["Proxmox VE 9.0 released with LXC features"]["section"] == "contour"
    assert by_title["Dev tool emerging signal"]["section"] == "weak"
    assert gpt_item["story_key"]
    assert "generated_at: '2026-12-21T04:00:00.000000Z'" in text
    assert "# ☀️ Радар · 21 декабря 2026" in text
    assert "## 🤖 AI" in text
    assert "1. [OpenAI releases GPT-5 with reasoning](<https://example.com/gpt5>)" in text
    assert "OpenAI announced GPT-5" in text
    assert "2 источника" in text
    assert "дублей: 1" in text
    assert "## 🏠 Контур дня: Homelab / Linux" in text
    assert "Proxmox VE 9.0 released with LXC features" in text
    assert "## 🌱 Слабый сигнал" in text
    assert "Dev tool emerging signal" in text
    assert "тренд темы 85" in text
    assert "## 🩹 Патчи" in text
    assert (
        "- [Ubuntu security update fixes OpenSSL vulnerability](<https://example.com/patch>)"
        in text
    )
    assert "## 🤔 Обратная связь" in text
    assert text.count("- [ ] 👍 полезно") == 3
    assert text.count("- [ ] 🔇 шум") == 3
    assert text.count("- [ ] 👀 следить") == 3
    assert text.count("- [ ] 🔍 разобрать") == 3
    assert "Отмечайте чекбоксы" in text

    with brief_db.read() as conn:
        artifact = conn.execute(
            "SELECT owner, kind, template, content_hash FROM artifacts WHERE path = ?",
            ("2026-12-21.md",),
        ).fetchone()
    assert artifact is not None
    assert artifact["owner"] == "module:brief"
    assert artifact["kind"] == "note"
    assert artifact["template"] == "brief:daily.md.j2"

    # Re-running on the same day is a successful no-op; content and artifact stay unchanged.
    clock = FakeClock(T0 + timedelta(hours=2))
    ctx2 = _context(cfg, brief_db, brief_module, clock=clock)
    await _run(brief_module, ctx2)
    assert target.read_text(encoding="utf-8") == text
    with brief_db.read() as conn:
        row = conn.execute(
            "SELECT content_hash FROM artifacts WHERE path = ?", ("2026-12-21.md",)
        ).fetchone()
    assert row is not None and row["content_hash"] == artifact["content_hash"]

    # A user-created file without an artifact is never overwritten.
    next_day = T0 + timedelta(days=1)
    user_file = cfg.vault_root / "2026-12-22.md"
    user_file.write_text("my own note\n", encoding="utf-8")
    ctx3 = _context(cfg, brief_db, brief_module, clock=FakeClock(next_day))
    await _run(brief_module, ctx3)
    assert user_file.read_text(encoding="utf-8") == "my own note\n"
    with brief_db.read() as conn:
        assert (
            conn.execute("SELECT 1 FROM artifacts WHERE path = '2026-12-22.md'").fetchone() is None
        )


async def test_brief_handler_empty_day_and_missing_processing_views(
    settings: Settings,
    brief_db: Database,
    brief_module: Any,
) -> None:
    ctx = _context(settings, brief_db, brief_module)
    await _run(brief_module, ctx)
    text = (settings.vault_root / "2026-12-21.md").read_text(encoding="utf-8")
    assert "# ☀️ Радар · 21 декабря 2026" in text
    assert "Сегодня новых значимых сюжетов нет" in text
    assert "## 🤖 AI" not in text
    assert "## 🤔 Обратная связь" not in text

    # Core-only DB without processing views gives a clear permanent error.
    core_db = Database(settings.data_dir / "core-only.db")
    settings.ensure_data_dirs()
    core_migrations = Path(__file__).resolve().parents[1] / "migrations" / "core"
    apply_pending(core_db, core_migrations, scope="core")
    ctx2 = _context(settings, core_db, brief_module, clock=FakeClock(T0 + timedelta(days=1)))
    with pytest.raises(PermanentJobError, match="requires the processing module"):
        await _run(brief_module, ctx2)


async def test_brief_uses_stack_actions_and_stack_patches(
    settings: Settings,
    brief_db: Database,
    brief_module: Any,
    tmp_path: Path,
) -> None:
    cfg = _seed_source(settings, brief_db, tmp_path)
    stack_module = build_stack({"eol_enabled": False})
    assert stack_module.migrations_dir is not None
    apply_pending(brief_db, stack_module.migrations_dir, scope="module:stack")
    repo = StackRepo(brief_db)
    inventory = [
        StackItem(
            item_key="homelab:proxmox-ve",
            contour="homelab",
            name="Proxmox VE",
            version="8.4",
            track=("releases", "eol", "regressions"),
            aliases=(),
            eol_product=None,
            source_file="_stack-homelab.md",
        ),
        StackItem(
            item_key="devops:kubernetes",
            contour="devops",
            name="Kubernetes",
            version="1.33",
            track=("releases",),
            aliases=(),
            eol_product=None,
            source_file="_stack-devops.md",
        ),
    ]
    repo.replace_inventory(inventory, now=T0)
    repo.replace_alerts(
        [
            StackAlert(
                item_key="homelab:proxmox-ve",
                contour="homelab",
                kind="regression",
                severity="act",
                title="Proxmox VE 8.4.1 kernel regression",
                url="https://forum.proxmox.com/threads/regression",
                reason="возможная регрессия или известная проблема",
                installed_version="8.4",
                candidate_version="8.4.1",
                raw_item_id=None,
                published_at=T0 - timedelta(hours=1),
            ),
            StackAlert(
                item_key="devops:kubernetes",
                contour="devops",
                kind="release",
                severity="plan",
                title="Kubernetes 1.34 released",
                url="https://kubernetes.io/blog/1-34",
                reason="доступна версия 1.34 (установлена 1.33)",
                installed_version="1.33",
                candidate_version="1.34",
                raw_item_id=None,
                published_at=T0 - timedelta(hours=2),
            ),
            StackAlert(
                item_key="devops:kubernetes",
                contour="devops",
                kind="patch",
                severity="act",
                title="Kubernetes security patch",
                url="https://kubernetes.io/blog/security",
                reason="обновление безопасности / патч",
                installed_version="1.33",
                candidate_version=None,
                raw_item_id=None,
                published_at=T0 - timedelta(hours=3),
            ),
        ],
        now=T0,
    )
    _add_story(
        brief_db,
        cfg,
        story_id=50,
        title="Generic processing patch story",
        text="Generic security patch not related to stack.",
        url="https://example.com/generic-patch",
        contour="patches",
        topic_id="patches",
        topic_label="Патчи и безопасность",
        score=60.0,
        source_count=1,
    )

    ctx = _context(cfg, brief_db, brief_module)
    await _run(brief_module, ctx)
    text = (cfg.vault_root / "2026-12-21.md").read_text(encoding="utf-8")
    assert "## 🔴 Требует действия (ваш стек)" in text
    assert (
        "[Proxmox VE 8.4.1 kernel regression](<https://forum.proxmox.com/threads/regression>)"
        in text
    )
    assert "установлено: 8.4" in text
    assert "доступно: 8.4.1" in text
    assert "регрессия" in text
    assert "## 🟡 Запланировать (ваш стек)" in text
    assert "[Kubernetes 1.34 released](<https://kubernetes.io/blog/1-34>)" in text
    assert text.index("## 🔴 Требует действия") < text.index("## 🟡 Запланировать")
    assert (
        text.index("## 🟡 Запланировать") < text.index("## 🤖 AI") if "## 🤖 AI" in text else True
    )
    assert "## 🩹 Патчи" in text
    assert "[Kubernetes security patch](<https://kubernetes.io/blog/security>)" in text
    assert "Generic processing patch story" not in text


async def test_brief_after_real_processing_pipeline(
    settings: Settings,
    brief_db: Database,
    brief_module: Any,
    tmp_path: Path,
) -> None:
    proc_module = build_processing({"story_window_hours": 48})
    proc_migrations = proc_module.migrations_dir
    assert proc_migrations is not None
    apply_pending(brief_db, proc_migrations, scope="module:processing")
    # brief_db already has brief migration applied by the fixture.
    assert proc_module.templates_dir is not None
    cfg = _seed_source(settings, brief_db, tmp_path)
    for idx, (title, summary, url, published) in enumerate(
        [
            (
                "OpenAI releases GPT-5 with reasoning benchmark results",
                "OpenAI announced GPT-5 with stronger reasoning for developers.",
                "https://example.com/e2e-ai",
                T0 - timedelta(hours=2),
            ),
            (
                "Proxmox VE 9.0 released with new LXC features",
                "Proxmox VE 9.0 brings new LXC container features and ZFS improvements.",
                "https://example.com/e2e-proxmox",
                T0 - timedelta(hours=1),
            ),
            (
                "Ubuntu security update fixes OpenSSL vulnerability",
                "Ubuntu released a security update and advisory for OpenSSL.",
                "https://example.com/e2e-patch",
                T0 - timedelta(minutes=30),
            ),
        ]
    ):
        RawItemsRepo(brief_db).upsert_entries(
            "src",
            [
                RawEntry(
                    external_id=f"e2e-{idx}",
                    url=url,
                    title=title,
                    summary=summary,
                    author=None,
                    published_at=published,
                    payload={"id": idx},
                )
            ],
            now=published,
        )
    clock = FakeClock(T0)
    proc_ctx = _context(
        cfg,
        brief_db,
        proc_module,
        clock=clock,
        extra_templates={
            "processing": proc_module.templates_dir,
            "brief": brief_module.templates_dir,
        },
    )
    proc_handler = proc_module.handlers[0]
    await proc_handler.run(
        proc_ctx,
        proc_handler.payload_model.model_validate({}),
    )
    brief_ctx = _context(cfg, brief_db, brief_module, clock=clock)
    await _run(brief_module, brief_ctx)
    text = (cfg.vault_root / "2026-12-21.md").read_text(encoding="utf-8")
    assert "OpenAI releases GPT-5" in text
    assert "Proxmox VE 9.0" in text
    assert "Ubuntu security update fixes OpenSSL vulnerability" in text
    assert "## 🩹 Патчи" in text


async def test_brief_schedule_integrates_with_bootstrap(
    settings: Settings,
    brief_db: Database,
    tmp_path: Path,
) -> None:
    modules_file = tmp_path / "modules.yaml"
    modules_file.write_text(
        "version: 1\n"
        "enabled: [processing, brief]\n"
        "config:\n"
        "  brief:\n"
        "    cron: '0 7 * * *'\n"
        "    timezone: Europe/Moscow\n",
        encoding="utf-8",
    )
    cfg = settings.model_copy(update={"modules_file": modules_file})
    loaded = load_modules(cfg)
    assert loaded.names() == ("processing", "brief")
    registry = build_registry(loaded)
    assert registry.get("brief.daily") is not None
    assert registry.get("brief.daily").concurrency_group == "default"
    assert registry.get("brief.weekly") is not None
    assert registry.get("brief.weekly").concurrency_group == "default"
    seed_schedules(brief_db, loaded.schedules(), now=T0)
    schedule = SchedulesRepo(brief_db).get("brief.daily")
    assert schedule is not None
    assert schedule.owner == "module:brief"
    assert schedule.kind == "cron"
    assert schedule.cron_expr == "0 7 * * *"
    assert schedule.timezone == "Europe/Moscow"
    assert schedule.enabled is True
    weekly_schedule = SchedulesRepo(brief_db).get("brief.weekly")
    assert weekly_schedule is not None
    assert weekly_schedule.owner == "module:brief"
    assert weekly_schedule.cron_expr == "0 7 * * 0"
    assert weekly_schedule.timezone == "Europe/Moscow"
    assert weekly_schedule.enabled is True
