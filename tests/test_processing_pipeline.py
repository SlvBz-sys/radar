from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from radar.bootstrap import load_modules
from radar.core.collect.sync import sync_sources
from radar.core.config import Settings
from radar.core.contracts import Module, RawEntry
from radar.core.db import Database
from radar.core.doctor import run_doctor
from radar.core.errors import JobCancelled
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.migrations import apply_pending
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.runtime import build_registry, ensure_schema_ready
from radar.core.scheduler.seeding import seed_schedules
from radar.core.timeutil import format_utc
from radar.core.vault.formatter import VaultFormatter
from radar.modules.processing import build as build_processing
from radar.modules.processing.handler import STATUS_NOTE_PATH
from tests.helpers import FakeClock, StubHttpClient

T0 = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def proc_module() -> Module:
    return build_processing(
        {
            "batch_size": 2,
            "story_window_hours": 48,
            "duplicate_threshold": 0.70,
            "story_threshold": 0.40,
            "trend_baseline_days": 3,
            "status_note": True,
        }
    )


@pytest.fixture
def proc_db(database: Database, proc_module: Module) -> Database:
    assert proc_module.migrations_dir is not None
    apply_pending(database, proc_module.migrations_dir, scope="module:processing")
    return database


def _seed_sources(settings: Settings, db: Database, tmp_path: Path) -> Settings:
    sources: list[dict[str, Any]] = [
        {
            "id": "src-a",
            "title": "Source A",
            "adapter": "rss",
            "endpoint": "https://a.example/feed",
            "poll_interval": "30m",
            "tags": ["ai"],
            "enabled": True,
        },
        {
            "id": "src-b",
            "title": "Source B",
            "adapter": "rss",
            "endpoint": "https://b.example/feed",
            "poll_interval": "30m",
            "tags": ["devops"],
            "enabled": True,
        },
        {
            "id": "github-ollama",
            "title": "Ollama releases",
            "adapter": "github_releases",
            "endpoint": "https://api.github.com/repos/ollama/ollama",
            "poll_interval": "12h",
            "tags": ["local-llm", "ai"],
            "enabled": True,
            "options": {"include_prereleases": False, "max_pages": 2},
        },
    ]
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "sources": sources}), encoding="utf-8")
    cfg = settings.model_copy(update={"sources_file": path})
    sync_sources(cfg, db, now=T0)
    return cfg


def _upsert(
    db: Database,
    *,
    source_id: str,
    external_id: str,
    title: str | None,
    summary: str | None,
    url: str | None,
    published_at: datetime | None,
    now: datetime = T0,
) -> int:
    repo = RawItemsRepo(db)
    repo.upsert_entries(
        source_id,
        [
            RawEntry(
                external_id=external_id,
                url=url,
                title=title,
                summary=summary,
                author=None,
                published_at=published_at,
                payload={"external_id": external_id},
            )
        ],
        now=now,
    )
    ids = repo.known_external_ids(source_id)
    assert external_id in ids
    with db.read() as conn:
        row = conn.execute(
            "SELECT id FROM raw_items WHERE source_id = ? AND external_id = ?",
            (source_id, external_id),
        ).fetchone()
    assert row is not None
    return int(row["id"])


def _context(
    settings: Settings, db: Database, module: Module
) -> tuple[RuntimeJobContext, FakeClock]:
    assert module.templates_dir is not None
    clock = FakeClock(T0)
    vault = VaultFormatter(
        settings,
        db,
        extra_template_dirs={"processing": module.templates_dir},
    )
    ctx = RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=clock,
        db=db,
        http=StubHttpClient(),
        vault=vault,
        log=get_logger("test.processing"),
    )
    return ctx, clock


async def _run(
    module: Module,
    ctx: RuntimeJobContext,
    payload: dict[str, Any] | None = None,
) -> None:
    handler = module.handlers[0]
    model = handler.payload_model.model_validate(payload or {})
    await handler.run(ctx, model)


def _snapshot(db: Database) -> dict[str, list[tuple[Any, ...]]]:
    with db.read() as conn:
        stories = [
            tuple(row)
            for row in conn.execute("SELECT * FROM mod_processing_stories ORDER BY id").fetchall()
        ]
        story_items = [
            tuple(row)
            for row in conn.execute(
                "SELECT * FROM mod_processing_story_items ORDER BY raw_item_id"
            ).fetchall()
        ]
        topic_scores = [
            tuple(row)
            for row in conn.execute(
                "SELECT * FROM mod_processing_topic_scores ORDER BY topic_id"
            ).fetchall()
        ]
        topic_daily = [
            tuple(row)
            for row in conn.execute(
                "SELECT * FROM mod_processing_topic_daily ORDER BY topic_id, day"
            ).fetchall()
        ]
    return {
        "stories": stories,
        "story_items": story_items,
        "topic_scores": topic_scores,
        "topic_daily": topic_daily,
    }


async def test_processing_story_view_exposes_primary_text(
    settings: Settings,
    proc_db: Database,
    proc_module: Module,
    tmp_path: Path,
) -> None:
    cfg = _seed_sources(settings, proc_db, tmp_path)
    _upsert(
        proc_db,
        source_id="src-a",
        external_id="view1",
        title="Proxmox VE 9.0 released",
        summary="<p>Proxmox VE 9.0 brings LXC and ZFS improvements for homelab servers.</p>",
        url="https://example.com/view1",
        published_at=T0 - timedelta(hours=1),
    )
    ctx, _ = _context(cfg, proc_db, proc_module)
    await _run(proc_module, ctx)
    with proc_db.read() as conn:
        row = conn.execute(
            "SELECT story_key, primary_text FROM processing_stories_v1 WHERE title LIKE 'Proxmox%'"
        ).fetchone()
    assert row is not None
    assert isinstance(row["story_key"], str) and len(row["story_key"]) == 64
    assert "LXC and ZFS improvements" in str(row["primary_text"])
    assert "<p>" not in str(row["primary_text"])


async def test_processing_pipeline_end_to_end(
    settings: Settings,
    proc_db: Database,
    proc_module: Module,
    tmp_path: Path,
) -> None:
    cfg = _seed_sources(settings, proc_db, tmp_path)
    a1 = _upsert(
        proc_db,
        source_id="src-a",
        external_id="a1",
        title="OpenAI releases GPT-5 with new reasoning model",
        summary="<p>OpenAI announced GPT-5 with stronger reasoning and benchmark results.</p>",
        url="https://example.com/news/gpt5?utm_source=newsletter",
        published_at=T0 - timedelta(hours=2),
    )
    b1 = _upsert(
        proc_db,
        source_id="src-b",
        external_id="b1",
        title="OpenAI releases GPT-5 with new reasoning model",
        summary="<p>OpenAI announced GPT-5 with stronger reasoning and benchmark results.</p>",
        url="https://example.com/news/gpt5",
        published_at=T0 - timedelta(hours=1),
    )
    b2 = _upsert(
        proc_db,
        source_id="src-b",
        external_id="b2",
        title="Proxmox VE 9.0 released with new LXC features",
        summary="Proxmox VE 9.0 brings LXC improvements, ZFS fixes and GPU passthrough for homelab.",
        url="https://example.org/proxmox-9",
        published_at=T0 - timedelta(hours=3),
    )
    gh1 = _upsert(
        proc_db,
        source_id="github-ollama",
        external_id="gh1",
        title="v0.30.8",
        summary="Fixed `ollama launch` selecting the wrong provider in some cases.",
        url="https://github.com/ollama/ollama/releases/tag/v0.30.8",
        published_at=T0 - timedelta(minutes=30),
    )
    old1 = _upsert(
        proc_db,
        source_id="src-a",
        external_id="old1",
        title="OpenAI GPT-3 retrospective from 2020",
        summary="Old OpenAI news about GPT-3 language models.",
        url="https://example.com/old-openai",
        published_at=T0 - timedelta(days=30),
    )

    ctx, _ = _context(cfg, proc_db, proc_module)
    await _run(proc_module, ctx)

    with proc_db.read() as conn:
        docs = {
            int(row["raw_item_id"]): row
            for row in conn.execute("SELECT * FROM mod_processing_documents").fetchall()
        }
        assert set(docs) == {a1, b1, b2, gh1, old1}
        assert docs[a1]["language"] == "en"
        assert docs[a1]["canonical_url"] == "https://example.com/news/gpt5"
        assert "<p>" not in str(docs[a1]["clean_text"])
        assert docs[a1]["processed_revision"] == 1
        assert docs[old1]["effective_at"] == format_utc(T0 - timedelta(days=30))

        # old item is extracted but outside the active story window
        story_members = {
            int(row["raw_item_id"]): row
            for row in conn.execute("SELECT * FROM mod_processing_story_items").fetchall()
        }
        assert old1 not in story_members
        assert {a1, b1, b2, gh1} <= set(story_members)
        assert story_members[a1]["story_id"] == story_members[b1]["story_id"]
        assert int(story_members[b1]["is_duplicate"]) == 1
        assert int(story_members[a1]["is_duplicate"]) == 0

        gpt_story_id = int(story_members[a1]["story_id"])
        gpt_story = conn.execute(
            "SELECT * FROM mod_processing_stories WHERE id = ?", (gpt_story_id,)
        ).fetchone()
        assert gpt_story is not None
        assert int(gpt_story["item_count"]) == 2
        assert int(gpt_story["source_count"]) == 2
        assert int(gpt_story["duplicate_count"]) == 1
        assert 0 < float(gpt_story["score"]) <= 100
        breakdown = json.loads(str(gpt_story["score_breakdown_json"]))
        assert breakdown["source_count"] == 2
        assert breakdown["duplicate_count"] == 1

        topics = {
            (int(row["raw_item_id"]), str(row["topic_id"])): row
            for row in conn.execute("SELECT * FROM mod_processing_item_topics").fetchall()
        }
        assert (a1, "ai-models") in topics
        assert (a1, "ai-research") in topics
        assert (b2, "proxmox-virtualization") in topics
        assert (gh1, "ai-infra") in topics
        # source tag hint contributes for local-llm
        assert "source:local-llm" in json.loads(
            str(topics[(gh1, "ai-infra")]["matched_terms_json"])
        )

        entities = {
            (int(row["raw_item_id"]), str(row["entity_key"]))
            for row in conn.execute("SELECT * FROM mod_processing_item_entities").fetchall()
        }
        assert (b2, "proxmox") in entities
        assert (gh1, "ollama") in entities
        versions = {
            (int(row["raw_item_id"]), str(row["product_key"]), str(row["version"]))
            for row in conn.execute("SELECT * FROM mod_processing_item_versions").fetchall()
        }
        assert (b2, "proxmox", "9.0") in versions
        assert (gh1, "ollama", "0.30.8") in versions

        # Active views work for downstream modules.
        story_rows = conn.execute(
            "SELECT * FROM processing_stories_v1 ORDER BY story_id"
        ).fetchall()
        assert len(story_rows) >= 3
        assert {row["story_id"] for row in story_rows} >= {gpt_story_id}
        item_rows = conn.execute("SELECT * FROM processing_story_items_v1").fetchall()
        assert len(item_rows) >= 4
        topic_rows = conn.execute("SELECT * FROM processing_topics_v1").fetchall()
        assert len(topic_rows) == 18
        topic_scores = {
            str(row["topic_id"]): row
            for row in conn.execute("SELECT * FROM mod_processing_topic_scores").fetchall()
        }
        assert int(topic_scores["ai-models"]["mentions_24h"]) >= 2
        assert float(topic_scores["ai-models"]["trend_score"]) > 0
        assert len(conn.execute("SELECT * FROM mod_processing_topic_daily").fetchall()) > 0

    note = cfg.vault_root / STATUS_NOTE_PATH
    assert note.is_file()
    text = note.read_text(encoding="utf-8")
    assert text.startswith(
        "---\ntype: radar-processing\ngenerator: processing\nowner: module:processing\n"
        "generated_at: "
    )
    assert "- documents total: 5" in text
    assert "- documents in active window: 4" in text
    assert "## Top stories" in text
    assert "OpenAI releases GPT-5" in text
    assert "Proxmox VE 9.0" in text
    assert "\n- **" in text
    assert "## Top topics" in text
    with proc_db.read() as conn:
        artifact = conn.execute(
            "SELECT owner, kind, template FROM artifacts WHERE path = ?", (STATUS_NOTE_PATH,)
        ).fetchone()
    assert artifact is not None
    assert artifact["owner"] == "module:processing"
    assert artifact["kind"] == "machine"
    assert artifact["template"] == "processing:status.md.j2"


async def test_processing_idempotent_and_windowed(
    settings: Settings,
    proc_db: Database,
    proc_module: Module,
    tmp_path: Path,
) -> None:
    cfg = _seed_sources(settings, proc_db, tmp_path)
    _upsert(
        proc_db,
        source_id="src-a",
        external_id="p1",
        title="Proxmox VE 9.0 released",
        summary="Proxmox VE 9.0 brings LXC and ZFS improvements.",
        url="https://example.com/p1",
        published_at=T0 - timedelta(hours=2),
    )
    _upsert(
        proc_db,
        source_id="src-b",
        external_id="k1",
        title="Kubernetes networking changes",
        summary="Kubernetes ingress and networking changes for cloud clusters.",
        url="https://example.com/k1",
        published_at=T0 - timedelta(hours=1),
    )
    ctx, clock = _context(cfg, proc_db, proc_module)
    await _run(proc_module, ctx)
    first = _snapshot(proc_db)
    with proc_db.read() as conn:
        first_doc_count = conn.execute(
            "SELECT COUNT(*) AS n FROM mod_processing_documents"
        ).fetchone()["n"]
        first_processed = conn.execute(
            "SELECT SUM(processed_revision) AS n FROM mod_processing_documents"
        ).fetchone()["n"]
    assert first_doc_count == 2
    assert first_processed == 2

    await _run(proc_module, ctx)
    assert _snapshot(proc_db) == first

    clock.set(T0 + timedelta(minutes=10))
    await _run(proc_module, ctx)
    later = _snapshot(proc_db)
    assert [row[0] for row in later["stories"]] == [row[0] for row in first["stories"]]
    assert [row[:5] for row in later["story_items"]] == [row[:5] for row in first["story_items"]]
    assert later["topic_daily"] == first["topic_daily"]
    with proc_db.read() as conn:
        assert (
            conn.execute("SELECT COUNT(*) AS n FROM mod_processing_documents").fetchone()["n"] == 2
        )


async def test_processing_reprocesses_changed_revision_and_full_rebuild(
    settings: Settings,
    proc_db: Database,
    proc_module: Module,
    tmp_path: Path,
) -> None:
    cfg = _seed_sources(settings, proc_db, tmp_path)
    first_id = _upsert(
        proc_db,
        source_id="src-a",
        external_id="x1",
        title="Proxmox VE 9.0 released",
        summary="Proxmox VE 9.0 brings LXC and ZFS improvements.",
        url="https://example.com/x1",
        published_at=T0 - timedelta(hours=2),
    )
    second_id = _upsert(
        proc_db,
        source_id="src-b",
        external_id="x2",
        title="Kubernetes networking changes",
        summary="Kubernetes ingress and networking changes for cloud clusters.",
        url="https://example.com/x2",
        published_at=T0 - timedelta(hours=1),
    )
    ctx, _ = _context(cfg, proc_db, proc_module)
    await _run(proc_module, ctx)
    with proc_db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM mod_processing_stories").fetchone()["n"] == 2

    # Change the first raw item into an exact duplicate of the second one.
    RawItemsRepo(proc_db).upsert_entries(
        "src-a",
        [
            RawEntry(
                external_id="x1",
                url="https://example.com/x1",
                title="Kubernetes networking changes",
                summary="Kubernetes ingress and networking changes for cloud clusters.",
                author=None,
                published_at=T0 - timedelta(hours=2),
                payload={"external_id": "x1"},
            )
        ],
        now=T0 + timedelta(minutes=5),
    )
    with proc_db.read() as conn:
        revision = conn.execute(
            "SELECT revision FROM raw_items WHERE id = ?", (first_id,)
        ).fetchone()["revision"]
    assert revision == 2

    await _run(proc_module, ctx)
    with proc_db.read() as conn:
        doc = conn.execute(
            "SELECT processed_revision, title_clean, content_hash "
            "FROM mod_processing_documents WHERE raw_item_id = ?",
            (first_id,),
        ).fetchone()
        assert doc["processed_revision"] == 2
        assert doc["title_clean"] == "Kubernetes networking changes"
        story_ids = {
            int(row["raw_item_id"]): int(row["story_id"])
            for row in conn.execute("SELECT * FROM mod_processing_story_items").fetchall()
        }
        assert story_ids[first_id] == story_ids[second_id]
        assert conn.execute("SELECT COUNT(*) AS n FROM mod_processing_stories").fetchone()["n"] == 1
        story = conn.execute("SELECT * FROM mod_processing_stories").fetchone()
        assert int(story["duplicate_count"]) == 1
        assert int(story["item_count"]) == 2
    incremental = _snapshot(proc_db)

    await _run(proc_module, ctx, {"mode": "full"})
    assert _snapshot(proc_db) == incremental
    with proc_db.read() as conn:
        doc = conn.execute(
            "SELECT processed_revision FROM mod_processing_documents WHERE raw_item_id = ?",
            (first_id,),
        ).fetchone()
        assert doc["processed_revision"] == 2


async def test_processing_respects_cancellation(
    settings: Settings,
    proc_db: Database,
    proc_module: Module,
    tmp_path: Path,
) -> None:
    cfg = _seed_sources(settings, proc_db, tmp_path)
    _upsert(
        proc_db,
        source_id="src-a",
        external_id="cancel1",
        title="Proxmox VE 9.0 released",
        summary="Proxmox VE 9.0 brings LXC improvements.",
        url="https://example.com/c1",
        published_at=T0 - timedelta(hours=1),
    )
    ctx, _ = _context(cfg, proc_db, proc_module)
    ctx.request_cancel("stop now")
    with pytest.raises(JobCancelled, match="stop now"):
        await _run(proc_module, ctx)
    with proc_db.read() as conn:
        assert (
            conn.execute("SELECT COUNT(*) AS n FROM mod_processing_documents").fetchone()["n"] == 0
        )


def test_processing_module_integrates_with_bootstrap(
    settings: Settings,
    proc_db: Database,
    tmp_path: Path,
) -> None:
    modules_file = tmp_path / "modules.yaml"
    modules_file.write_text(
        "version: 1\n"
        "enabled: [processing]\n"
        "config:\n"
        "  processing:\n"
        "    interval_seconds: 300\n"
        "    timezone: UTC\n",
        encoding="utf-8",
    )
    cfg = settings.model_copy(update={"modules_file": modules_file})
    loaded = load_modules(cfg)
    assert loaded.names() == ("processing",)
    module = loaded.modules[0]
    assert module.migrations_dir is not None
    # proc_db already has the module migration; ensure schema readiness and registry work.
    ensure_schema_ready(cfg, proc_db, loaded)
    checks = run_doctor(cfg, proc_db, modules=loaded)
    by_name = {check.name: check for check in checks}
    assert by_name["schema:module:processing"].status == "ok"
    registry = build_registry(loaded)
    assert registry.get("processing.update") is not None
    assert registry.get("processing.update").concurrency_group == "cpu"

    seed_schedules(proc_db, loaded.schedules(), now=T0)
    schedule = SchedulesRepo(proc_db).get("processing.update")
    assert schedule is not None
    assert schedule.owner == "module:processing"
    assert schedule.interval_seconds == 300
    assert schedule.timezone == "UTC"
    assert schedule.payload() == {}
