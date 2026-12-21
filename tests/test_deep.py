from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from radar.ai.client import ChatOutcome, WebResult, WebSearchOutcome
from radar.bootstrap import load_modules
from radar.core.collect.sync import sync_sources
from radar.core.config import Settings
from radar.core.contracts import RawEntry
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.migrations import apply_pending
from radar.core.repositories.artifacts import ArtifactsRepo
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.runtime import build_registry
from radar.core.scheduler.seeding import seed_schedules
from radar.core.vault.formatter import VaultFormatter
from radar.modules.brief import build as build_brief
from radar.modules.brief.repository import BriefItemRecord, BriefRepo
from radar.modules.deep import build as build_deep
from radar.modules.deep.config import DeepConfig
from radar.modules.deep.models import DeepRequest
from radar.modules.deep.repository import DeepRepo
from radar.modules.deep.research import (
    _brief_from_writer_json,
    _parse_str_list,
    _plan_from_json,
)
from radar.modules.deep.retrieval import (
    clean_excerpt,
    retrieve_archive_evidence,
    search_archive,
)
from radar.modules.deep.watcher import handle_deep_watch
from tests.helpers import FakeClock, StubHttpClient

T0 = datetime(2026, 12, 21, 4, 0, 0, tzinfo=UTC)
DEEP_STATUS_NOTE = "_machine/deep.md"


@pytest.fixture
def deep_module():  # type: ignore[no-untyped-def]
    return build_deep(
        {
            "interval_seconds": 60,
            "max_archive_items": 5,
            "max_evidence_chars": 300,
            "request_budget_usd": 0.60,
            "web_enabled": False,
        }
    )


@pytest.fixture
def deep_db(database: Database, deep_module: Any) -> Database:
    assert deep_module.migrations_dir is not None
    apply_pending(database, deep_module.migrations_dir, scope="module:deep")
    return database


def _seed_source(settings: Settings, db: Database, tmp_path: Path) -> Settings:
    sources = [
        {
            "id": "proxmox-forum",
            "title": "Proxmox Forum",
            "adapter": "rss",
            "endpoint": "https://forum.proxmox.com/feed",
            "poll_interval": "2h",
            "tags": ["homelab", "proxmox"],
            "enabled": True,
        },
        {
            "id": "lwn",
            "title": "LWN",
            "adapter": "rss",
            "endpoint": "https://lwn.net/headlines/rss",
            "poll_interval": "2h",
            "tags": ["linux", "kernel"],
            "enabled": True,
        },
    ]
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "sources": sources}), encoding="utf-8")
    cfg = settings.model_copy(update={"sources_file": path})
    sync_sources(cfg, db, now=T0)
    return cfg


def _add_raw(
    db: Database,
    *,
    source_id: str,
    external_id: str,
    title: str,
    summary: str,
    url: str,
    published_at: datetime,
) -> int:
    RawItemsRepo(db).upsert_entries(
        source_id,
        [
            RawEntry(
                external_id=external_id,
                url=url,
                title=title,
                summary=summary,
                author=None,
                published_at=published_at,
                payload={"id": external_id},
            )
        ],
        now=T0,
    )
    with db.read() as conn:
        row = conn.execute(
            "SELECT id FROM raw_items WHERE source_id = ? AND external_id = ?",
            (source_id, external_id),
        ).fetchone()
    assert row is not None
    return int(row["id"])


def _context(
    settings: Settings,
    db: Database,
    module: Any,
    *,
    clock: FakeClock | None = None,
    extra_templates: dict[str, Path] | None = None,
) -> RuntimeJobContext:
    assert module.templates_dir is not None
    dirs = {"deep": module.templates_dir}
    if extra_templates:
        dirs.update(extra_templates)
    return RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=clock if clock is not None else FakeClock(T0),
        db=db,
        http=StubHttpClient(),
        vault=VaultFormatter(settings, db, extra_template_dirs=dirs),
        log=get_logger("test.deep"),
    )


class FakeAiClient:
    def __init__(
        self,
        *,
        configured: bool = True,
        web_results: tuple[WebResult, ...] = (),
        web_error: str | None = None,
        planner_content: str | None = None,
        writer_content: str | None = None,
        verifier_content: str | None = None,
        chat_cost: float = 0.001,
    ) -> None:
        self.is_configured = configured
        self.web_results = web_results
        self.web_error = web_error
        self.planner_content = planner_content
        self.writer_content = writer_content
        self.verifier_content = verifier_content
        self.chat_cost = chat_cost
        self.chat_calls: list[dict[str, Any]] = []
        self.web_calls: list[str] = []

    async def chat(
        self,
        *,
        system_prompt: str,
        user_content: str,
        mode: str = "fast",
        operation: str = "chat",
        max_output_tokens: int | None = None,
        now: datetime | None = None,
    ) -> ChatOutcome:
        del system_prompt, max_output_tokens, now
        self.chat_calls.append({"operation": operation, "mode": mode, "user_content": user_content})
        payload = json.loads(user_content)
        if operation == "deep_plan":
            content = self.planner_content or json.dumps(
                {
                    "queries": ["proxmox ve 9.3 LXC", "zfs snapshot"],
                    "subquestions": ["Что нового в Proxmox VE 9.3?"],
                }
            )
        elif operation == "deep_writer":
            if self.writer_content is not None:
                content = self.writer_content
            else:
                evidence = payload["evidence"]
                first_id = evidence[0]["id"]
                content = json.dumps(
                    {
                        "title": "Proxmox VE 9.3: что важно",
                        "summary": "Proxmox VE 9.3 улучшает LXC и ZFS.",
                        "sections": [
                            {
                                "heading": "Что произошло",
                                "body": "Вышел Proxmox VE 9.3 с улучшениями LXC.",
                            }
                        ],
                        "claims": [
                            {
                                "id": 1,
                                "text": "Proxmox VE 9.3 улучшает LXC",
                                "evidence_ids": [first_id],
                                "kind": "fact",
                            }
                        ],
                        "open_questions": ["Когда обновлять кластер?"],
                        "confidence": "medium",
                    },
                    ensure_ascii=False,
                )
        elif operation == "deep_verify":
            content = self.verifier_content or json.dumps(
                {
                    "verdicts": [{"id": 1, "supported": True, "comment": "подтверждено архивом"}],
                    "confidence": "high",
                    "notes": "утверждение подтверждено",
                },
                ensure_ascii=False,
            )
        else:
            content = "{}"
        return ChatOutcome(
            content=content,
            prompt_tokens=10,
            completion_tokens=10,
            cost_usd=self.chat_cost,
        )

    async def web_search(
        self,
        query: str,
        *,
        operation: str = "web_search",
        now: datetime | None = None,
    ) -> WebSearchOutcome:
        del operation, now
        self.web_calls.append(query)
        if self.web_error is not None:
            return WebSearchOutcome(error=self.web_error)
        return WebSearchOutcome(results=self.web_results, cost_usd=0.01)


def test_deep_config_and_module_contract() -> None:
    cfg = DeepConfig()
    assert cfg.interval_seconds == 60
    assert cfg.timezone == "Europe/Moscow"
    assert cfg.inbox_file == "inbox.md"
    assert cfg.default_level == "standard"
    assert cfg.web_enabled is False
    assert cfg.max_archive_items == 20
    assert cfg.request_budget_usd == 0.60
    assert cfg.fetch_pages is False
    assert cfg.max_page_bytes == 2_000_000
    assert cfg.fetch_timeout_seconds == 15.0

    for bad in (
        {"unknown": 1},
        {"interval_seconds": 30},
        {"timezone": "Mars/Phobos"},
        {"inbox_file": "../inbox.md"},
        {"default_level": "ultra"},
        {"max_archive_items": 0},
        {"request_budget_usd": 0},
    ):
        with pytest.raises(ConfigError, match="Invalid deep config"):
            build_deep(bad)
        with pytest.raises(ValidationError):
            DeepConfig.model_validate(bad)

    module = build_deep({"interval_seconds": 120, "timezone": "UTC", "web_enabled": True})
    assert module.name == "deep"
    assert module.migrations_dir is not None
    assert (module.migrations_dir / "0001_deep_init.sql").is_file()
    assert module.templates_dir is not None
    assert (module.templates_dir / "brief.md.j2").is_file()
    assert (module.templates_dir / "status.md.j2").is_file()
    handlers = {spec.type: spec for spec in module.handlers}
    assert set(handlers) == {"deep.watch", "deep.research"}
    assert handlers["deep.watch"].concurrency_group == "default"
    assert handlers["deep.research"].concurrency_group == "llm"
    assert handlers["deep.research"].timeout_seconds == 600
    assert len(module.schedules) == 1
    schedule = module.schedules[0]
    assert schedule.id == "deep.watch"
    assert schedule.interval_seconds == 120
    assert schedule.timezone == "UTC"


def test_parse_helpers_and_archive_retrieval(
    settings: Settings, deep_db: Database, tmp_path: Path
) -> None:
    cfg = _seed_source(settings, deep_db, tmp_path)
    _add_raw(
        deep_db,
        source_id="proxmox-forum",
        external_id="pve93",
        title="Proxmox VE 9.3 released with LXC improvements",
        summary="<p>Proxmox VE 9.3 brings new LXC features and ZFS fixes.</p>",
        url="https://forum.proxmox.com/threads/pve93",
        published_at=T0,
    )
    _add_raw(
        deep_db,
        source_id="lwn",
        external_id="garden",
        title="Gardening tips for spring",
        summary="How to grow tomatoes.",
        url="https://lwn.net/Articles/garden",
        published_at=T0,
    )
    hits = search_archive(deep_db, "Proxmox VE 9.3 LXC", limit=5, max_chars=200)
    assert len(hits) == 1
    assert hits[0].title.startswith("Proxmox VE 9.3")
    assert "<p>" not in hits[0].excerpt
    assert "Proxmox VE 9.3 brings" in hits[0].excerpt
    evidence = retrieve_archive_evidence(
        deep_db,
        ["Proxmox VE 9.3", "LXC"],
        limit=5,
        max_chars=200,
    )
    assert len(evidence) == 1
    assert evidence[0].id == "A1"
    assert evidence[0].kind == "archive"
    assert evidence[0].url == "https://forum.proxmox.com/threads/pve93"

    assert clean_excerpt("<script>x</script><b>Hello</b> world", max_chars=100) == "Hello world"
    assert clean_excerpt(None, max_chars=10) == ""
    assert _parse_str_list([" a ", "", 3, "b"]) == ["a", "b"]
    plan = _plan_from_json("not json", "Proxmox VE 9.3 LXC", DeepConfig())
    assert plan.queries and "proxmox" in plan.queries[0].lower()
    bad_writer = _brief_from_writer_json(
        json.dumps({"title": "T", "summary": "S", "claims": [{"text": "x"}]}),
        question="Q",
        evidence=evidence,
    )
    assert bad_writer.title == "T"
    assert bad_writer.sections == ()
    assert bad_writer.claims[0].evidence_ids == ()
    assert cfg.vault_root.is_dir()


def test_deep_writer_parse_rejects_empty_summary(settings: Settings, deep_db: Database) -> None:
    from radar.modules.deep.research import DeepGenerationError

    with pytest.raises(DeepGenerationError, match="empty summary"):
        _brief_from_writer_json(
            json.dumps({"title": "T"}),
            question="Q",
            evidence=[],
        )
    assert settings.vault_root.is_dir()
    assert deep_db.path.is_file()


async def test_deep_watch_creates_requests_jobs_and_status_note(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
) -> None:
    brief_module = build_brief({})
    assert brief_module.migrations_dir is not None
    apply_pending(deep_db, brief_module.migrations_dir, scope="module:brief")
    repo = BriefRepo(deep_db)
    repo.replace_brief_items(
        note_path="2026-12-21.md",
        date_iso="2026-12-21",
        items=[
            BriefItemRecord(
                section="ai",
                story_key="key-openai",
                story_id=10,
                title="OpenAI releases GPT-5.1",
                url="https://example.com/gpt51",
                source_id="src",
                topic_id="ai-models",
                contour="ai",
            )
        ],
        now=T0,
    )
    (settings.vault_root / "inbox.md").write_text(
        "# Inbox\n\n"
        "!deep express Что нового в Proxmox VE 9.3?\n"
        "!deep standard Как работает ZFS snapshot?\n"
        "!deep express Что нового в Proxmox VE 9.3?\n"
        "```\n!deep Игнорировать в коде\n```\n",
        encoding="utf-8",
    )
    (settings.vault_root / "2026-12-21.md").write_text(
        "# ☀️ Радар\n\n"
        "1. [OpenAI releases GPT-5.1](<https://example.com/gpt51>) #deep\n"
        "   - 2 источника\n\n"
        "2. [Другой пункт](<https://example.com/other>) `#deep`\n",
        encoding="utf-8",
    )

    ctx = _context(settings, deep_db, deep_module)
    await handle_deep_watch(
        ctx, deep_module.handlers[0].payload_model.model_validate({}), config=DeepConfig()
    )
    requests = repo_requests(deep_db)
    assert len(requests) == 3
    by_question = {request.question: request for request in requests}
    assert by_question["Что нового в Proxmox VE 9.3?"].level == "express"
    assert by_question["Как работает ZFS snapshot?"].level == "standard"
    brief_request = by_question["OpenAI releases GPT-5.1"]
    assert brief_request.source == "brief"
    assert brief_request.source_ref == "2026-12-21.md:key-openai"
    assert brief_request.context["story_key"] == "key-openai"
    jobs = JobsRepo(deep_db).list(type_name="deep.research")
    assert len(jobs) == 3
    assert {job.status for job in jobs} == {"queued"}
    status = settings.vault_root / DEEP_STATUS_NOTE
    assert status.is_file()
    text = status.read_text(encoding="utf-8")
    assert "type: radar-deep-status" in text
    assert "queued=3" in text
    assert "Что нового в Proxmox VE 9.3?" in text

    # Second scan is idempotent.
    await handle_deep_watch(
        ctx, deep_module.handlers[0].payload_model.model_validate({}), config=DeepConfig()
    )
    assert len(repo_requests(deep_db)) == 3
    assert len(JobsRepo(deep_db).list(type_name="deep.research")) == 3


def repo_requests(db: Database) -> list[DeepRequest]:
    return DeepRepo(db).recent_requests(limit=100)


async def test_deep_research_pipeline_and_note_write(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_source(settings, deep_db, tmp_path)
    _add_raw(
        deep_db,
        source_id="proxmox-forum",
        external_id="pve93",
        title="Proxmox VE 9.3 released with LXC improvements",
        summary="Proxmox VE 9.3 brings new LXC features and ZFS fixes.",
        url="https://forum.proxmox.com/threads/pve93",
        published_at=T0,
    )
    repo = DeepRepo(deep_db)
    request_id, created = repo.create_request(
        source="inbox",
        source_ref="ref-pve93",
        question="Что нового в Proxmox VE 9.3?",
        context={"line": "!deep standard Что нового в Proxmox VE 9.3?"},
        level="standard",
        now=T0,
    )
    assert created
    fake = FakeAiClient()
    monkeypatch.setattr(
        "radar.modules.deep.research._make_client",
        lambda db: fake,
    )
    handler = next(spec for spec in deep_module.handlers if spec.type == "deep.research")
    payload = handler.payload_model.model_validate({"request_id": request_id})
    ctx = _context(settings, deep_db, deep_module)
    await handler.run(ctx, payload)

    stored = repo.get_request(request_id)
    assert stored is not None
    assert stored.status == "done"
    assert stored.result_path is not None
    assert stored.result_path.startswith("deep/2026-12-21-")
    note_path = settings.vault_root / stored.result_path
    assert note_path.is_file()
    text = note_path.read_text(encoding="utf-8")
    assert text.startswith("---\ntype: deep-brief\ngenerator: deep\nowner: module:deep\n")
    assert "# Proxmox VE 9.3: что важно" in text
    assert "Proxmox VE 9.3 улучшает LXC и ZFS." in text
    assert "Вышел Proxmox VE 9.3 с улучшениями LXC." in text
    assert "## Ключевые утверждения" in text
    assert "Proxmox VE 9.3 улучшает LXC" in text
    assert "## Доказательства" in text
    assert (
        "[Proxmox VE 9.3 released with LXC improvements](<https://forum.proxmox.com/threads/pve93>)"
        in text
    )
    artifact = ArtifactsRepo(deep_db).get(stored.result_path)
    assert artifact is not None
    assert artifact.owner == "module:deep"
    assert artifact.kind == "note"
    assert artifact.template == "deep:brief.md.j2"
    assert [call["operation"] for call in fake.chat_calls] == [
        "deep_plan",
        "deep_writer",
        "deep_verify",
    ]
    assert fake.chat_calls[1]["mode"] == "strong"
    assert (settings.vault_root / DEEP_STATUS_NOTE).is_file()
    status_text = (settings.vault_root / DEEP_STATUS_NOTE).read_text(encoding="utf-8")
    assert "done=1" in status_text
    assert stored.result_path in status_text

    # Re-running a completed request is a no-op.
    await handler.run(ctx, payload)
    assert len(fake.chat_calls) == 3
    assert note_path.read_text(encoding="utf-8") == text


async def test_deep_research_web_search_budget_and_unavailable(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_source(settings, deep_db, tmp_path)
    _add_raw(
        deep_db,
        source_id="proxmox-forum",
        external_id="pve93",
        title="Proxmox VE 9.3 released with LXC improvements",
        summary="Proxmox VE 9.3 brings new LXC features and ZFS fixes.",
        url="https://forum.proxmox.com/threads/pve93",
        published_at=T0,
    )
    repo = DeepRepo(deep_db)
    request_id, _ = repo.create_request(
        source="inbox",
        source_ref="ref-web",
        question="Что нового в Proxmox VE 9.3?",
        context={},
        level="standard",
        now=T0,
    )
    request = repo.get_request(request_id)
    assert request is not None
    http_result = WebResult(
        url="https://example.com/web",
        title="Proxmox web page",
        content="Web passage about Proxmox VE 9.3.",
        published_at=None,
    )
    fake = FakeAiClient(web_results=(http_result,))
    cfg = DeepConfig(web_enabled=True, max_archive_items=5, max_evidence_chars=300)
    from radar.modules.deep.research import research_request

    brief, evidence, warnings, cost = await research_request(
        deep_db,
        request,
        config=cfg,
        now=T0,
        ai_client=fake,  # type: ignore[arg-type]
    )
    assert warnings == []
    assert cost > 0
    assert {item.id for item in evidence} >= {"A1", "W1"}
    assert fake.web_calls == ["proxmox ve 9.3 LXC", "zfs snapshot"]
    assert brief.confidence == "high"
    assert brief.claims[0].supported is True

    # Web search errors degrade to archive-only without failing the brief.
    fake_error = FakeAiClient(web_error="HTTP 403: web search off")
    brief2, evidence2, warnings2, _ = await research_request(
        deep_db,
        request,
        config=cfg,
        now=T0,
        ai_client=fake_error,  # type: ignore[arg-type]
    )
    assert any("web search failed" in warning for warning in warnings2)
    assert any(item.kind == "archive" for item in evidence2)
    assert brief2.title

    # Missing AI key marks request failed without creating a note.
    fake_unconfigured = FakeAiClient(configured=False)
    monkeypatch.setattr(
        "radar.modules.deep.research._make_client",
        lambda db: fake_unconfigured,
    )
    handler = next(spec for spec in deep_module.handlers if spec.type == "deep.research")
    ctx = _context(settings, deep_db, deep_module)
    await handler.run(ctx, handler.payload_model.model_validate({"request_id": request_id}))
    stored = repo.get_request(request_id)
    assert stored is not None
    assert stored.status == "failed"
    assert "API key" in (stored.error or "")
    notes = (
        list((settings.vault_root / "deep").glob("*.md"))
        if (settings.vault_root / "deep").exists()
        else []
    )
    assert notes == []


async def test_deep_module_integrates_with_bootstrap(
    settings: Settings,
    deep_db: Database,
    tmp_path: Path,
) -> None:
    modules_file = tmp_path / "modules.yaml"
    modules_file.write_text(
        "version: 1\nenabled: [ai, deep]\nconfig:\n  deep:\n    interval_seconds: 120\n",
        encoding="utf-8",
    )
    cfg = settings.model_copy(update={"modules_file": modules_file})
    loaded = load_modules(cfg)
    assert loaded.names() == ("ai", "deep")
    registry = build_registry(loaded)
    assert registry.get("deep.watch") is not None
    assert registry.get("deep.research") is not None
    seed_schedules(deep_db, loaded.schedules(), now=T0)
    from radar.core.repositories.schedules import SchedulesRepo

    schedule = SchedulesRepo(deep_db).get("deep.watch")
    assert schedule is not None
    assert schedule.owner == "module:deep"
    assert schedule.interval_seconds == 120


async def test_deep_express_skips_planner_and_verifier(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_source(settings, deep_db, tmp_path)
    _add_raw(
        deep_db,
        source_id="proxmox-forum",
        external_id="pve93",
        title="Proxmox VE 9.3 released with LXC improvements",
        summary="Proxmox VE 9.3 brings new LXC features and ZFS fixes.",
        url="https://forum.proxmox.com/threads/pve93",
        published_at=T0,
    )
    repo = DeepRepo(deep_db)
    request_id, _ = repo.create_request(
        source="inbox",
        source_ref="ref-express",
        question="Что нового в Proxmox VE 9.3?",
        context={},
        level="express",
        now=T0,
    )
    fake = FakeAiClient()
    monkeypatch.setattr("radar.modules.deep.research._make_client", lambda db: fake)
    handler = next(spec for spec in deep_module.handlers if spec.type == "deep.research")
    ctx = _context(settings, deep_db, deep_module)
    await handler.run(ctx, handler.payload_model.model_validate({"request_id": request_id}))
    stored = repo.get_request(request_id)
    assert stored is not None and stored.status == "done"
    assert [call["operation"] for call in fake.chat_calls] == ["deep_writer"]
    assert fake.chat_calls[0]["mode"] == "fast"
    assert stored.result_path is not None
    note_text = (settings.vault_root / stored.result_path).read_text(encoding="utf-8")
    assert "level: express" in note_text
    assert "## Ключевые утверждения" in note_text
    assert "⚠️" not in note_text


async def test_deep_research_no_evidence_and_invalid_verifier(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from radar.modules.deep.research import DeepUnavailableError, research_request

    _seed_source(settings, deep_db, tmp_path)
    repo = DeepRepo(deep_db)
    request_id, _ = repo.create_request(
        source="inbox",
        source_ref="ref-empty",
        question="Very obscure zzz query",
        context={},
        level="standard",
        now=T0,
    )
    request = repo.get_request(request_id)
    assert request is not None
    with pytest.raises(DeepUnavailableError, match="no relevant evidence"):
        await research_request(
            deep_db,
            request,
            config=DeepConfig(),
            now=T0,
            ai_client=FakeAiClient(),  # type: ignore[arg-type]
        )

    _add_raw(
        deep_db,
        source_id="proxmox-forum",
        external_id="pve93",
        title="Proxmox VE 9.3 released with LXC improvements",
        summary="Proxmox VE 9.3 brings new LXC features.",
        url="https://forum.proxmox.com/threads/pve93",
        published_at=T0,
    )
    request2_id, _ = repo.create_request(
        source="inbox",
        source_ref="ref-bad-verifier",
        question="Proxmox VE 9.3 LXC",
        context={},
        level="standard",
        now=T0,
    )
    request2 = repo.get_request(request2_id)
    assert request2 is not None
    fake_bad = FakeAiClient(verifier_content="not json")
    brief, evidence, warnings, _ = await research_request(
        deep_db,
        request2,
        config=DeepConfig(),
        now=T0,
        ai_client=fake_bad,  # type: ignore[arg-type]
    )
    assert evidence and evidence[0].id == "A1"
    assert brief.verification_failed is True
    assert brief.claims[0].supported is None
    assert any("verifier returned invalid JSON" in w for w in warnings)

    # Very expensive calls stop verification when the per-request budget is reached.
    request3_id, _ = repo.create_request(
        source="inbox",
        source_ref="ref-budget",
        question="Proxmox VE 9.3 LXC",
        context={},
        level="max",
        now=T0,
    )
    request3 = repo.get_request(request3_id)
    assert request3 is not None
    fake_expensive = FakeAiClient(chat_cost=0.30)
    brief3, _, warnings3, cost = await research_request(
        deep_db,
        request3,
        config=DeepConfig(request_budget_usd=0.6),
        now=T0,
        ai_client=fake_expensive,  # type: ignore[arg-type]
    )
    assert cost == pytest.approx(0.60)
    assert brief3.verification_failed is True
    assert any("request budget reached" in w for w in warnings3)
    assert [c["operation"] for c in fake_expensive.chat_calls] == [
        "deep_plan",
        "deep_writer",
    ]


async def test_deep_note_renders_warnings_when_web_fails(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_source(settings, deep_db, tmp_path)
    _add_raw(
        deep_db,
        source_id="proxmox-forum",
        external_id="pve93",
        title="Proxmox VE 9.3 released with LXC improvements",
        summary="Proxmox VE 9.3 brings new LXC features.",
        url="https://forum.proxmox.com/threads/pve93",
        published_at=T0,
    )
    repo = DeepRepo(deep_db)
    request_id, _ = repo.create_request(
        source="inbox",
        source_ref="ref-web-warning",
        question="Proxmox VE 9.3 LXC",
        context={},
        level="standard",
        now=T0,
    )
    fake = FakeAiClient(web_error="HTTP 403: web search off")
    monkeypatch.setattr("radar.modules.deep.research._make_client", lambda db: fake)
    web_module = build_deep({"web_enabled": True, "max_web_queries": 1})
    handler = next(spec for spec in web_module.handlers if spec.type == "deep.research")
    ctx = _context(settings, deep_db, web_module)
    await handler.run(ctx, handler.payload_model.model_validate({"request_id": request_id}))
    stored = repo.get_request(request_id)
    assert stored is not None and stored.status == "done"
    assert stored.result_path is not None
    note_text = (settings.vault_root / stored.result_path).read_text(encoding="utf-8")
    assert "## Замечания" in note_text
    assert "web search failed: HTTP 403: web search off" in note_text


async def test_deep_watch_checkbox_requests_and_legacy_tags(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
) -> None:
    brief_module = build_brief({})
    assert brief_module.migrations_dir is not None
    apply_pending(deep_db, brief_module.migrations_dir, scope="module:brief")
    BriefRepo(deep_db).replace_brief_items(
        note_path="2026-12-22.md",
        date_iso="2026-12-22",
        items=[
            BriefItemRecord(
                section="ai",
                story_key="key-unchecked",
                story_id=10,
                title="Unchecked box item",
                url="https://example.com/unchecked",
                source_id="src",
                topic_id="ai-models",
                contour="ai",
            ),
            BriefItemRecord(
                section="contour",
                story_key="key-checked",
                story_id=20,
                title="Checked box item",
                url="https://example.com/checked",
                source_id="src",
                topic_id="proxmox-virtualization",
                contour="homelab",
            ),
            BriefItemRecord(
                section="weak",
                story_key="key-legacy",
                story_id=30,
                title="Legacy tag item",
                url="https://example.com/legacy",
                source_id="src",
                topic_id="devops",
                contour="devops",
            ),
        ],
        now=T0,
    )
    note = settings.vault_root / "2026-12-22.md"
    base_text = """# ☀️ Радар

1. [Unchecked box item](<https://example.com/unchecked>) — excerpt
   - meta
   - [ ] 👍 полезно
   - [ ] 🔍 разобрать

2. [Checked box item](<https://example.com/checked>) — excerpt
   - meta
   - [x] 🔍 разобрать

3. [Legacy tag item](<https://example.com/legacy>) — excerpt #deep
   - meta
"""
    note.write_text(base_text, encoding="utf-8")
    ctx = _context(settings, deep_db, deep_module)
    await handle_deep_watch(
        ctx, deep_module.handlers[0].payload_model.model_validate({}), config=DeepConfig()
    )
    requests = repo_requests(deep_db)
    assert len(requests) == 2
    by_key = {request.source_ref.split(":", 1)[1]: request for request in requests}
    assert set(by_key) == {"key-checked", "key-legacy"}
    assert by_key["key-checked"].source == "brief"
    assert by_key["key-checked"].question == "Checked box item"
    assert by_key["key-checked"].level == "standard"
    assert by_key["key-checked"].context["story_key"] == "key-checked"
    assert by_key["key-legacy"].source == "brief"
    jobs = JobsRepo(deep_db).list(type_name="deep.research")
    assert len(jobs) == 2

    # Unchecking and re-checking the box does not remove or duplicate the request.
    note.write_text(base_text.replace("- [x] 🔍 разобрать", "- [ ] 🔍 разобрать"), encoding="utf-8")
    await handle_deep_watch(
        ctx, deep_module.handlers[0].payload_model.model_validate({}), config=DeepConfig()
    )
    note.write_text(base_text, encoding="utf-8")
    await handle_deep_watch(
        ctx, deep_module.handlers[0].payload_model.model_validate({}), config=DeepConfig()
    )
    assert len(repo_requests(deep_db)) == 2
    assert len(JobsRepo(deep_db).list(type_name="deep.research")) == 2


async def test_deep_research_fetches_full_pages_with_snippet_fallback(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from radar.modules.deep.fetch import PageFetchError
    from radar.modules.deep.research import research_request

    repo = DeepRepo(deep_db)
    request_id, _ = repo.create_request(
        source="inbox",
        source_ref="ref-page-fetch",
        question="Proxmox VE 9.3 changes",
        context={},
        level="standard",
        now=T0,
    )
    request = repo.get_request(request_id)
    assert request is not None
    web_results = (
        WebResult(
            url="https://example.com/full",
            title="Full page",
            content="Short snippet from search.",
        ),
        WebResult(
            url="https://example.com/blocked",
            title="Blocked page",
            content="Snippet survives when page fetch fails.",
        ),
    )
    fake = FakeAiClient(web_results=web_results)
    fetched: list[str] = []

    async def page_fetcher(url: str) -> str:
        fetched.append(url)
        if url.endswith("/full"):
            return "Full page text about Proxmox VE 9.3 with much more detail than a snippet."
        raise PageFetchError("Blocked non-public address 127.0.0.1")

    cfg = DeepConfig(
        web_enabled=True,
        fetch_pages=True,
        max_web_queries=1,
        max_web_results=2,
        max_evidence_chars=400,
        max_archive_items=5,
    )
    brief, evidence, warnings, _ = await research_request(
        deep_db,
        request,
        config=cfg,
        now=T0,
        ai_client=fake,  # type: ignore[arg-type]
        page_fetcher=page_fetcher,
    )
    assert fetched == ["https://example.com/full", "https://example.com/blocked"]
    web_items = [item for item in evidence if item.kind == "web"]
    assert len(web_items) == 2
    assert web_items[0].source == "web · page"
    assert "Full page text about Proxmox VE 9.3" in web_items[0].excerpt
    assert web_items[1].source == "web"
    assert "Snippet survives" in web_items[1].excerpt
    assert any("page fetch failed" in warning for warning in warnings)
    assert any("Blocked non-public address" in warning for warning in warnings)
    assert brief.title

    # Software toggle: fetch_pages=False keeps the snippet and never calls the fetcher.
    fetched.clear()
    cfg_off = cfg.model_copy(update={"fetch_pages": False})
    _, evidence_off, warnings_off, _ = await research_request(
        deep_db,
        request,
        config=cfg_off,
        now=T0,
        ai_client=FakeAiClient(web_results=web_results),  # type: ignore[arg-type]
        page_fetcher=page_fetcher,
    )
    assert fetched == []
    assert all(item.source == "web" for item in evidence_off if item.kind == "web")
    assert not any("page fetch failed" in warning for warning in warnings_off)


async def test_deep_watch_same_question_different_levels(
    settings: Settings,
    deep_db: Database,
    deep_module: Any,
) -> None:
    (settings.vault_root / "inbox.md").write_text(
        "# Inbox\n\n"
        "!deep express Что нового в OpenCode 2.6.4\n"
        "!deep standard Что нового в OpenCode 2.6.4\n"
        "!deep standard Что нового в OpenCode 2.6.4\n",
        encoding="utf-8",
    )
    ctx = _context(settings, deep_db, deep_module)
    await handle_deep_watch(
        ctx, deep_module.handlers[0].payload_model.model_validate({}), config=DeepConfig()
    )
    requests = repo_requests(deep_db)
    assert len(requests) == 2
    by_level = {request.level: request for request in requests}
    assert set(by_level) == {"express", "standard"}
    assert by_level["express"].source_ref != by_level["standard"].source_ref
    assert by_level["standard"].question == "Что нового в OpenCode 2.6.4"
    jobs = JobsRepo(deep_db).list(type_name="deep.research")
    assert len(jobs) == 2
    assert {job.priority for job in jobs} == {20, 25}

    # Re-scanning is idempotent; legacy question-only source_ref rows are still matched by
    # question+level lookup.
    await handle_deep_watch(
        ctx, deep_module.handlers[0].payload_model.model_validate({}), config=DeepConfig()
    )
    assert len(repo_requests(deep_db)) == 2
