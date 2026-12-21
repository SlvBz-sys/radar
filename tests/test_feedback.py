from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from radar.bootstrap import load_modules
from radar.core.config import Settings
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.migrations import apply_pending
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.runtime import build_registry
from radar.core.scheduler.seeding import seed_schedules
from radar.core.vault.formatter import VaultFormatter
from radar.modules.brief import build as build_brief
from radar.modules.brief.repository import BriefItemRecord, BriefRepo
from radar.modules.feedback import build as build_feedback
from radar.modules.feedback.config import FeedbackConfig
from radar.modules.feedback.handler import STATUS_NOTE_PATH
from radar.modules.feedback.models import BriefItemLog
from radar.modules.feedback.parser import parse_note_reactions
from radar.modules.feedback.repository import FeedbackRepo, weight_for
from tests.helpers import FakeClock, StubHttpClient

T0 = datetime(2026, 12, 21, 4, 0, 0, tzinfo=UTC)


@pytest.fixture
def feedback_module():  # type: ignore[no-untyped-def]
    return build_feedback(
        {
            "interval_seconds": 900,
            "timezone": "Europe/Moscow",
            "up_weight": 0.10,
            "follow_weight": 0.05,
            "noise_weight": 0.15,
        }
    )


@pytest.fixture
def feedback_db(database: Database, feedback_module: Any) -> Database:
    brief_module = build_brief({})
    assert brief_module.migrations_dir is not None
    apply_pending(database, brief_module.migrations_dir, scope="module:brief")
    assert feedback_module.migrations_dir is not None
    apply_pending(database, feedback_module.migrations_dir, scope="module:feedback")
    return database


def _context(
    settings: Settings,
    db: Database,
    module: Any,
    *,
    clock: FakeClock | None = None,
) -> RuntimeJobContext:
    assert module.templates_dir is not None
    vault = VaultFormatter(
        settings,
        db,
        extra_template_dirs={"feedback": module.templates_dir},
    )
    return RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=clock if clock is not None else FakeClock(T0),
        db=db,
        http=StubHttpClient(),
        vault=vault,
        log=get_logger("test.feedback"),
    )


async def _run(module: Any, ctx: RuntimeJobContext) -> None:
    handler = module.handlers[0]
    await handler.run(ctx, handler.payload_model.model_validate({}))


def test_feedback_config_and_module_contract() -> None:
    cfg = FeedbackConfig()
    assert cfg.interval_seconds == 900
    assert cfg.timezone == "Europe/Moscow"
    assert cfg.up_weight == 0.10
    assert cfg.follow_weight == 0.05
    assert cfg.noise_weight == 0.15
    assert cfg.min_weight == 0.5
    assert cfg.max_weight == 1.5
    assert cfg.status_note is True

    for bad in (
        {"unknown": 1},
        {"interval_seconds": 30},
        {"timezone": "Mars/Phobos"},
        {"up_weight": 2},
        {"noise_weight": -0.1},
        {"min_weight": 2.0, "max_weight": 1.0},
    ):
        with pytest.raises(ConfigError, match="Invalid feedback config"):
            build_feedback(bad)
        with pytest.raises(ValidationError):
            FeedbackConfig.model_validate(bad)

    module = build_feedback({"interval_seconds": 600, "timezone": "UTC"})
    assert module.name == "feedback"
    assert module.migrations_dir is not None
    assert (module.migrations_dir / "0001_feedback_init.sql").is_file()
    assert module.templates_dir is not None
    assert (module.templates_dir / "status.md.j2").is_file()
    assert len(module.handlers) == 1
    handler = module.handlers[0]
    assert handler.type == "feedback.scan"
    assert handler.concurrency_group == "default"
    with pytest.raises(ValidationError):
        handler.payload_model.model_validate({"x": 1})
    schedule = module.schedules[0]
    assert schedule.id == "feedback.scan"
    assert schedule.job_type == "feedback.scan"
    assert schedule.interval_seconds == 600
    assert schedule.timezone == "UTC"


def test_weight_formula_and_clamping() -> None:
    cfg = FeedbackConfig()
    assert weight_for(0, 0, 0, cfg) == 1.0
    assert weight_for(1, 0, 0, cfg) == 1.1
    assert weight_for(1, 1, 0, cfg) == 1.15
    assert weight_for(0, 0, 1, cfg) == 0.85
    assert weight_for(10, 10, 0, cfg) == 1.5
    assert weight_for(0, 0, 10, cfg) == 0.5


def test_parse_reactions_from_lines_and_sub_lines() -> None:
    items = [
        BriefItemLog(
            note_path="2026-12-21.md",
            section="ai",
            story_key="key-ai",
            story_id=10,
            title="OpenAI releases GPT-5",
            url="https://example.com/gpt5",
            source_id="src-a",
            topic_id="ai-models",
            contour="ai",
        ),
        BriefItemLog(
            note_path="2026-12-21.md",
            section="contour",
            story_key="key-proxmox",
            story_id=20,
            title="Proxmox VE 9.0 released",
            url="https://example.com/proxmox",
            source_id="src-b",
            topic_id="proxmox-virtualization",
            contour="homelab",
        ),
        BriefItemLog(
            note_path="2026-12-21.md",
            section="weak",
            story_key="key-k8s",
            story_id=30,
            title="Kubernetes networking changes",
            url="https://example.com/k8s",
            source_id="src-c",
            topic_id="kubernetes-cloudnative",
            contour="devops",
        ),
    ]
    text = """# Brief

1. [OpenAI releases GPT-5](<https://example.com/gpt5>) — excerpt
   - 2 источника · score 73.4 #radar/up

2. [Proxmox VE 9.0 released](<https://example.com/proxmox>) #radar/noise
   - meta

3. [Kubernetes networking changes](<https://example.com/k8s>) #radar/follow #radar/up

## Обратная связь
- `#radar/up` — полезно · `#radar/noise` — шум
- #radar/follow
"""
    reactions = parse_note_reactions("2026-12-21.md", text, items)
    pairs = [(r.item_ref, r.tag) for r in reactions]
    assert ("key-ai", "up") in pairs
    assert ("key-proxmox", "noise") in pairs
    assert ("key-k8s", "follow") in pairs
    assert ("key-k8s", "up") in pairs
    assert len(reactions) == 4
    assert all(r.note_path == "2026-12-21.md" for r in reactions)
    assert next(r for r in reactions if r.item_ref == "key-ai").topic_id == "ai-models"

    # Tags inside inline code or in the feedback heading are ignored; blank lines reset context.
    assert parse_note_reactions("x.md", text, []) == []


async def test_feedback_scan_recomputes_reactions_and_weights(
    settings: Settings,
    feedback_db: Database,
    feedback_module: Any,
) -> None:
    brief_repo = BriefRepo(feedback_db)
    items = [
        BriefItemRecord(
            section="ai",
            story_key="key-ai",
            story_id=10,
            title="OpenAI releases GPT-5",
            url="https://example.com/gpt5",
            source_id="src-a",
            topic_id="ai-models",
            contour="ai",
        ),
        BriefItemRecord(
            section="contour",
            story_key="key-proxmox",
            story_id=20,
            title="Proxmox VE 9.0 released",
            url="https://example.com/proxmox",
            source_id="src-b",
            topic_id="proxmox-virtualization",
            contour="homelab",
        ),
        BriefItemRecord(
            section="weak",
            story_key="key-k8s",
            story_id=30,
            title="Kubernetes networking changes",
            url="https://example.com/k8s",
            source_id="src-c",
            topic_id="kubernetes-cloudnative",
            contour="devops",
        ),
    ]
    brief_repo.replace_brief_items(
        note_path="2026-12-21.md",
        date_iso="2026-12-21",
        items=items,
        now=T0,
    )
    note = settings.vault_root / "2026-12-21.md"
    text = """# ☀️ Радар

1. [OpenAI releases GPT-5](<https://example.com/gpt5>) — excerpt
   - 2 источника · score 73.4 #radar/up

2. [Proxmox VE 9.0 released](<https://example.com/proxmox>) #radar/noise

3. [Kubernetes networking changes](<https://example.com/k8s>) #radar/follow #radar/up

## Обратная связь
- `#radar/up` — полезно · `#radar/noise` — шум
"""
    note.write_text(text, encoding="utf-8")
    # A non-brief note should be ignored.
    (settings.vault_root / "_stack-homelab.md").write_text(
        "https://example.com/gpt5 #radar/up\n",
        encoding="utf-8",
    )

    ctx = _context(settings, feedback_db, feedback_module)
    await _run(feedback_module, ctx)

    repo = FeedbackRepo(feedback_db)
    summary = repo.load_summary(notes_scanned=1)
    assert summary.notes_scanned == 1
    assert summary.reactions_total == 4
    assert summary.up_total == 2
    assert summary.noise_total == 1
    assert summary.follow_total == 1
    assert summary.topics_tracked == 3
    assert summary.sources_tracked == 3
    assert (
        dict((topic, weight) for topic, weight, *_ in summary.top_topics)["kubernetes-cloudnative"]
        == 1.15
    )
    assert (
        dict((topic, weight) for topic, weight, *_ in summary.top_topics)["proxmox-virtualization"]
        == 0.85
    )
    assert dict((source, weight) for source, weight, *_ in summary.top_sources)["src-a"] == 1.1

    status = settings.vault_root / STATUS_NOTE_PATH
    assert status.is_file()
    status_text = status.read_text(encoding="utf-8")
    assert status_text.startswith(
        "---\ntype: radar-feedback\ngenerator: feedback\nowner: module:feedback\n"
    )
    assert "- reactions total: 4 (up=2, noise=1, follow=1)" in status_text
    assert "`kubernetes-cloudnative` — weight 1.15" in status_text
    with feedback_db.read() as conn:
        artifact = conn.execute(
            "SELECT owner, kind, template FROM artifacts WHERE path = ?", (STATUS_NOTE_PATH,)
        ).fetchone()
        reactions = conn.execute(
            "SELECT tag, story_key, topic_id, source_id FROM mod_feedback_reactions "
            "ORDER BY note_path, item_ref, tag"
        ).fetchall()
    assert artifact is not None
    assert artifact["owner"] == "module:feedback"
    assert artifact["kind"] == "machine"
    assert artifact["template"] == "feedback:status.md.j2"
    assert len(reactions) == 4
    assert all(row["story_key"] for row in reactions)

    # Removing a tag from the user's note removes the reaction on the next scan.
    note.write_text(
        text.replace("   - 2 источника · score 73.4 #radar/up", "   - 2 источника · score 73.4"),
        encoding="utf-8",
    )
    await _run(feedback_module, ctx)
    summary2 = repo.load_summary(notes_scanned=1)
    assert summary2.reactions_total == 3
    assert summary2.up_total == 1
    assert all(topic != "ai-models" for topic, *_ in summary2.top_topics)


async def test_feedback_scan_reports_missing_brief_table(
    settings: Settings,
    database: Database,
    feedback_module: Any,
) -> None:
    assert feedback_module.migrations_dir is not None
    apply_pending(database, feedback_module.migrations_dir, scope="module:feedback")
    ctx = _context(settings, database, feedback_module)
    await _run(feedback_module, ctx)
    text = (settings.vault_root / STATUS_NOTE_PATH).read_text(encoding="utf-8")
    assert "## Errors" in text
    assert "brief module tables are missing" in text


def test_feedback_module_integrates_with_bootstrap(
    settings: Settings,
    feedback_db: Database,
    tmp_path: Path,
) -> None:
    modules_file = tmp_path / "modules.yaml"
    modules_file.write_text(
        "version: 1\nenabled: [brief, feedback]\nconfig:\n  feedback:\n    interval_seconds: 600\n",
        encoding="utf-8",
    )
    cfg = settings.model_copy(update={"modules_file": modules_file})
    loaded = load_modules(cfg)
    assert loaded.names() == ("brief", "feedback")
    registry = build_registry(loaded)
    assert registry.get("feedback.scan") is not None
    seed_schedules(feedback_db, loaded.schedules(), now=T0)
    schedule = SchedulesRepo(feedback_db).get("feedback.scan")
    assert schedule is not None
    assert schedule.owner == "module:feedback"
    assert schedule.interval_seconds == 600


def test_parse_reactions_from_checkboxes_and_legacy_tags() -> None:
    items = [
        BriefItemLog(
            note_path="2026-12-22.md",
            section="ai",
            story_key="key-ai",
            story_id=10,
            title="OpenAI releases GPT-5",
            url="https://example.com/gpt5",
            source_id="src-a",
            topic_id="ai-models",
            contour="ai",
        ),
        BriefItemLog(
            note_path="2026-12-22.md",
            section="contour",
            story_key="key-proxmox",
            story_id=20,
            title="Proxmox VE 9.0 released",
            url="https://example.com/proxmox",
            source_id="src-b",
            topic_id="proxmox-virtualization",
            contour="homelab",
        ),
        BriefItemLog(
            note_path="2026-12-22.md",
            section="weak",
            story_key="key-k8s",
            story_id=30,
            title="Kubernetes networking changes",
            url="https://example.com/k8s",
            source_id="src-c",
            topic_id="kubernetes-cloudnative",
            contour="devops",
        ),
    ]
    text = """# ☀️ Радар

1. [OpenAI releases GPT-5](<https://example.com/gpt5>) — excerpt
   - 2 источника · score 73.4
   - [x] 👍 полезно
   - [ ] 🔇 шум
   - [X] 👀 следить
   - [x] 🔍 разобрать

2. [Proxmox VE 9.0 released](<https://example.com/proxmox>) — excerpt #radar/up
   - meta
   - [x] 👍 полезно
   - [ ] 🔍 разобрать

3. [Kubernetes networking changes](<https://example.com/k8s>) — excerpt
   - [ ] 👍 полезно
   - [x] 🔇 шум
   - [ ] 👀 следить

## 🤔 Обратная связь
- Отмечайте чекбоксы под пунктом: 👍 полезно · 🔇 шум · 👀 следить
"""
    reactions = parse_note_reactions("2026-12-22.md", text, items)
    pairs = [(r.item_ref, r.tag) for r in reactions]
    assert ("key-ai", "up") in pairs
    assert ("key-ai", "follow") in pairs
    assert ("key-ai", "noise") not in pairs
    assert ("key-proxmox", "noise") not in pairs
    assert ("key-proxmox", "up") in pairs
    assert ("key-k8s", "noise") in pairs
    assert ("key-k8s", "up") not in pairs
    # Deep checkbox is ignored by feedback; checked legacy tag + checked box dedupe to one.
    assert all(r.tag != "deep" for r in reactions)
    assert sum(1 for r in reactions if r.item_ref == "key-proxmox" and r.tag == "up") == 1
    assert len(reactions) == 4
    assert all(r.story_key for r in reactions)
