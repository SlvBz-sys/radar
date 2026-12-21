from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from radar.ai.client import ChatOutcome, WebResult, WebSearchOutcome
from radar.bootstrap import load_modules
from radar.core.config import Settings
from radar.core.contracts import RawEntry
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.jobs.context import RuntimeJobContext
from radar.core.logging import get_logger
from radar.core.migrations import apply_pending
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.runtime import build_registry
from radar.core.scheduler.seeding import seed_schedules
from radar.core.vault.formatter import VaultFormatter
from radar.modules.samari import build as build_samari
from radar.modules.samari.config import SamariConfig
from radar.modules.samari.generator import (
    SamariGenerationError,
    archive_sources,
    parse_lab_json,
    parse_lesson_json,
)
from radar.modules.samari.handler import STATUS_NOTE_PATH
from radar.modules.samari.knowledge import load_knowledge, parse_knowledge
from radar.modules.samari.models import ConceptRow, LessonRecord
from radar.modules.samari.reactions import parse_reactions
from radar.modules.samari.repository import SamariRepo
from radar.modules.samari.selector import select_next, select_week_concepts
from tests.helpers import FakeClock, StubHttpClient

# Monday 2026-12-21 08:30 MSK (05:30 UTC)
T0 = datetime(2026, 12, 21, 5, 30, 0, tzinfo=UTC)
# Tuesday 2026-12-22 08:30 MSK
T1 = T0 + timedelta(days=1)

LESSON_JSON = json.dumps(
    {
        "title": "Из чего состоит Linux",
        "why": "Понимание базы поможет дальше.",
        "essence": "Linux — это ядро и userspace.",
        "mental_model": "Ядро управляет железом, userspace — программами.",
        "commands": "```bash\nuname -a\n```",
        "mistakes": "Не путать ядро и дистрибутив.",
        "quiz": [
            {"question": "Что такое ядро?", "answer": "Посредник между железом и программами."}
        ],
        "practice": "Запустите `uname -a` на linux-lab.",
        "connections": "Связано с процессами.",
        "sources_note": "Проверено по man 1 uname.",
    },
    ensure_ascii=False,
)

LAB_JSON = json.dumps(
    {
        "title": "Лабораторная: знакомство с linux-lab",
        "goal": "Проверить окружение и базовые команды.",
        "prereqs": ["linux-lab запущена"],
        "steps": [
            {
                "title": "Проверить систему",
                "commands": "uname -a\ncat /etc/os-release",
                "expected": "Вывод версии ядра и дистрибутива.",
                "troubleshooting": "Проверьте подключение к VM.",
            }
        ],
        "final_checks": ["Команды выполнены на учебной VM"],
    },
    ensure_ascii=False,
)


@pytest.fixture
def samari_module() -> Any:
    return build_samari(
        {
            "scan_interval_seconds": 300,
            "web_search_enabled": True,
            "max_search_queries": 1,
            "max_sources": 3,
            "max_archive_items": 2,
            "request_budget_usd": 0.25,
        }
    )


@pytest.fixture
def samari_db(database: Database, samari_module: Any) -> Database:
    assert samari_module.migrations_dir is not None
    apply_pending(database, samari_module.migrations_dir, scope="module:samari")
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
        extra_template_dirs={"samari": module.templates_dir},
    )
    return RuntimeJobContext(
        job_id=1,
        config=settings,
        clock=clock if clock is not None else FakeClock(T0),
        db=db,
        http=StubHttpClient(),
        vault=vault,
        log=get_logger("test.samari"),
    )


class FakeSamariAI:
    def __init__(
        self,
        *,
        configured: bool = True,
        lesson_json: str = LESSON_JSON,
        lab_json: str = LAB_JSON,
        web_error: str | None = None,
        web_results: tuple[WebResult, ...] = (),
        chat_cost: float = 0.01,
    ) -> None:
        self.is_configured = configured
        self.lesson_json = lesson_json
        self.lab_json = lab_json
        self.web_error = web_error
        self.web_results = web_results or (
            WebResult(
                url="https://man7.org/linux/man-pages/man1/uname.1.html",
                title="uname(1) - Linux manual page",
                content="uname -- print system information",
            ),
        )
        self.chat_cost = chat_cost
        self.chat_calls: list[dict[str, Any]] = []
        self.web_calls: list[str] = []

    def model_for(self, mode: str = "fast") -> str:
        return "fake-strong" if mode == "strong" else "fake-fast"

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
        del system_prompt, user_content, max_output_tokens, now
        self.chat_calls.append({"operation": operation, "mode": mode})
        content = self.lab_json if operation == "samari_lab" else self.lesson_json
        return ChatOutcome(
            content=content, prompt_tokens=10, completion_tokens=10, cost_usd=self.chat_cost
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
        return WebSearchOutcome(results=self.web_results, cost_usd=0.0)


def test_samari_config_and_module_contract() -> None:
    cfg = SamariConfig()
    assert cfg.timezone == "Europe/Moscow"
    assert cfg.lesson_cron == "30 8 * * 1-5"
    assert cfg.lab_cron == "0 10 * * 6"
    assert cfg.review_cron == "0 10 * * 0"
    assert cfg.scan_interval_seconds == 900
    assert cfg.lessons_dir == "samari"
    assert cfg.request_budget_usd == 0.25

    for bad in (
        {"unknown": 1},
        {"timezone": "Mars/Phobos"},
        {"lesson_cron": "not a cron"},
        {"scan_interval_seconds": 30},
        {"lessons_dir": "../samari"},
        {"request_budget_usd": 0},
        {"max_sources": 50},
    ):
        with pytest.raises(ConfigError, match="Invalid samari config"):
            build_samari(bad)
        with pytest.raises(ValidationError):
            SamariConfig.model_validate(bad)

    module = build_samari({"scan_interval_seconds": 600, "timezone": "UTC"})
    assert module.name == "samari"
    assert module.migrations_dir is not None
    assert (module.migrations_dir / "0001_samari_init.sql").is_file()
    assert module.templates_dir is not None
    for name in ("lesson.md.j2", "lab.md.j2", "week.md.j2", "index.md.j2", "status.md.j2"):
        assert (module.templates_dir / name).is_file()
    handlers = {spec.type: spec for spec in module.handlers}
    assert set(handlers) == {"samari.lesson", "samari.lab", "samari.review", "samari.scan"}
    assert handlers["samari.lesson"].concurrency_group == "llm"
    assert handlers["samari.lab"].concurrency_group == "llm"
    assert handlers["samari.review"].concurrency_group == "default"
    assert len(module.schedules) == 4
    schedules = {spec.id: spec for spec in module.schedules}
    assert schedules["samari.lesson"].cron == "30 8 * * 1-5"
    assert schedules["samari.lab"].cron == "0 10 * * 6"
    assert schedules["samari.review"].cron == "0 10 * * 0"
    assert schedules["samari.scan"].interval_seconds == 600


def test_knowledge_map_is_full_valid_and_acyclic() -> None:
    knowledge = load_knowledge()
    assert len(knowledge.domains) == 15
    assert len(knowledge.concepts) == 150
    assert knowledge.by_id["boot-linux-architecture"].prereqs == ()
    assert knowledge.by_id["trbl-runbook"].domain == "troubleshooting"
    roots = [concept for concept in knowledge.concepts if not concept.prereqs]
    assert len(roots) >= 10
    assert all(concept.domain in knowledge.domains for concept in knowledge.concepts)

    with pytest.raises(ConfigError, match="unknown prerequisite"):
        parse_knowledge(
            {
                "version": 1,
                "domains": [{"id": "d", "title": "D"}],
                "concepts": [{"id": "a", "domain": "d", "title": "A", "prereqs": ["missing"]}],
            }
        )
    with pytest.raises(ConfigError, match="Cyclic"):
        parse_knowledge(
            {
                "version": 1,
                "domains": [{"id": "d", "title": "D"}],
                "concepts": [
                    {"id": "a", "domain": "d", "title": "A", "prereqs": ["b"]},
                    {"id": "b", "domain": "d", "title": "B", "prereqs": ["a"]},
                ],
            }
        )


def _concept(
    concept_id: str,
    *,
    domain: str = "d",
    prereqs: tuple[str, ...] = (),
    state: str = "unknown",
    needs_review: bool = False,
    last_lesson_at: str | None = None,
    difficulty: int = 1,
) -> ConceptRow:
    return ConceptRow(
        concept_id=concept_id,
        domain=domain,
        title=concept_id,
        prereqs=prereqs,
        difficulty=difficulty,
        state=state,
        needs_review=needs_review,
        last_lesson_at=last_lesson_at,
    )


def _lesson(
    lesson_date: str,
    concept_ids: tuple[str, ...],
    *,
    kind: str = "lesson",
    note_path: str | None = None,
) -> LessonRecord:
    return LessonRecord(
        id=1,
        kind=kind,
        lesson_date=lesson_date,
        week_iso="2026-W52",
        title="t",
        note_path=note_path or f"samari/{lesson_date}-t.md",
        concept_ids=concept_ids,
        model="fake-strong",
        cost_usd=0.01,
        created_at=T0,
    )


def test_selector_frontier_prereqs_review_and_balance() -> None:
    today = datetime(2026, 12, 21, tzinfo=UTC).date()
    concepts = [
        _concept("a", domain="d1"),
        _concept("b", domain="d2"),
        _concept("c", domain="d1", prereqs=("a",)),
        _concept("known", domain="d2", state="known"),
        _concept("recent", domain="d3"),
        _concept(
            "review", domain="d4", state="read", needs_review=True, last_lesson_at="2026-12-18"
        ),
    ]
    lessons = [
        _lesson("2026-12-19", ("recent",)),
        _lesson("2026-12-20", ("a",)),
    ]
    selected = select_next(concepts, lessons, today=today, limit=3)
    ids = [row.concept_id for row in selected]
    assert "known" not in ids
    assert "c" not in ids  # prerequisite a is still unknown
    assert "a" not in ids  # too recent without needs_review
    assert "b" in ids
    assert "review" in ids
    # A satisfied prerequisite opens the next concept.
    concepts[0] = _concept("a", domain="d1", state="read")
    lessons = []
    ids = [row.concept_id for row in select_next(concepts, lessons, today=today, limit=4)]
    assert "c" in ids
    # Weekly concepts helper only takes daily lessons within bounds.
    week = select_week_concepts(
        concepts,
        [_lesson("2026-12-21", ("a", "c")), _lesson("2026-12-27", ("b",), kind="lab")],
        week_start=datetime(2026, 12, 21).date(),
        week_end=datetime(2026, 12, 27).date(),
    )
    assert [row.concept_id for row in week] == ["a", "c"]


def test_reactions_parser_ignores_unchecked_and_lab_boxes() -> None:
    text = """# Урок

- [ ] 🟢 уже знаю
- [x] 🆕 новое
- [X] 🔥 сложно
- [ ] 🙂 легко
- [ ] Шаг выполнен
- [x] Проверить систему
"""
    assert parse_reactions(text) == {"new", "hard"}
    assert parse_reactions("") == set()
    assert parse_reactions("- [x] уже знаю\n- [x] легко\n") == {"knew", "easy"}
    assert parse_reactions("- [ ] 🟢 уже знаю\n- [x] 🔍 разобрать\n") == set()


def test_parse_lesson_and_lab_errors() -> None:
    content = parse_lesson_json(LESSON_JSON)
    assert content.title == "Из чего состоит Linux"
    assert content.quiz and content.quiz[0].question == "Что такое ядро?"
    with pytest.raises(SamariGenerationError, match="invalid JSON"):
        parse_lesson_json("not json")
    with pytest.raises(SamariGenerationError, match="empty title"):
        parse_lesson_json(json.dumps({"title": "T"}))
    lab = parse_lab_json(LAB_JSON)
    assert lab.steps and lab.steps[0].title == "Проверить систему"
    with pytest.raises(SamariGenerationError, match="no steps"):
        parse_lab_json(json.dumps({"title": "L", "goal": "G", "steps": []}))


async def test_samari_lesson_creates_note_records_and_is_idempotent(
    settings: Settings,
    samari_db: Database,
    samari_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSamariAI()
    monkeypatch.setattr("radar.modules.samari.generator._make_client", lambda db: fake)
    handler = next(spec for spec in samari_module.handlers if spec.type == "samari.lesson")
    ctx = _context(settings, samari_db, samari_module, clock=FakeClock(T0))
    await handler.run(ctx, handler.payload_model.model_validate({}))

    repo = SamariRepo(samari_db)
    lesson = repo.get_lesson("lesson", "2026-12-21")
    assert lesson is not None
    assert lesson.week_iso == "2026-W52"
    assert lesson.note_path.startswith("samari/2026-12-21-")
    assert lesson.model == "fake-strong"
    assert lesson.cost_usd == pytest.approx(0.01)
    assert len(lesson.concept_ids) == 1
    assert [call["operation"] for call in fake.chat_calls] == ["samari_lesson"]
    assert fake.chat_calls[0]["mode"] == "strong"
    assert fake.web_calls and "Linux man page" in fake.web_calls[0]

    note_path = settings.vault_root / lesson.note_path
    assert note_path.is_file()
    text = note_path.read_text(encoding="utf-8")
    assert text.startswith("---\ntype: linux-summary\ngenerator: samari\nowner: module:samari\n")
    assert "# 🧠 Из чего состоит Linux" in text
    assert "## Зачем это знать" in text
    assert "## Команды и как читать их вывод" in text
    assert "## Проверь себя" in text
    assert "## Микро" not in text
    assert "- [ ] 🟢 уже знаю" in text
    assert "- [ ] 🆕 новое" in text
    assert "- [ ] 🔥 сложно" in text
    assert "- [ ] 🙂 легко" in text
    assert "uname(1) - Linux manual page" in text
    assert "https://man7.org/linux/man-pages/man1/uname.1.html" in text
    assert "## Замечания" not in text

    index_path = settings.vault_root / "samari" / "index.md"
    status_path = settings.vault_root / STATUS_NOTE_PATH
    assert index_path.is_file()
    assert status_path.is_file()
    assert "type: radar-samari-index" in index_path.read_text(encoding="utf-8")
    assert "lesson=1" in status_path.read_text(encoding="utf-8")
    assert "samari/2026-12-21-" in status_path.read_text(encoding="utf-8")

    # Same day run is a no-op: no extra AI calls and note is untouched.
    ctx2 = _context(settings, samari_db, samari_module, clock=FakeClock(T0 + timedelta(hours=1)))
    await handler.run(ctx2, handler.payload_model.model_validate({}))
    assert len(fake.chat_calls) == 1
    assert note_path.read_text(encoding="utf-8") == text


async def test_samari_lesson_unavailable_and_web_warning(
    settings: Settings,
    samari_db: Database,
    samari_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSamariAI(configured=False)
    monkeypatch.setattr("radar.modules.samari.generator._make_client", lambda db: fake)
    handler = next(spec for spec in samari_module.handlers if spec.type == "samari.lesson")
    ctx = _context(settings, samari_db, samari_module, clock=FakeClock(T0))
    await handler.run(ctx, handler.payload_model.model_validate({}))
    repo = SamariRepo(samari_db)
    assert repo.get_lesson("lesson", "2026-12-21") is None
    assert (
        not list((settings.vault_root / "samari").glob("2026-12-21-*.md"))
        if (settings.vault_root / "samari").exists()
        else True
    )
    status_text = (settings.vault_root / STATUS_NOTE_PATH).read_text(encoding="utf-8")
    assert "API key is not configured" in status_text

    # Web search failure degrades to a warning inside the lesson note.
    fake_ok = FakeSamariAI(web_error="HTTP 503: search down")
    monkeypatch.setattr("radar.modules.samari.generator._make_client", lambda db: fake_ok)
    ctx2 = _context(settings, samari_db, samari_module, clock=FakeClock(T1))
    await handler.run(ctx2, handler.payload_model.model_validate({}))
    lesson = repo.get_lesson("lesson", "2026-12-22")
    assert lesson is not None
    assert lesson.note_path
    text = (settings.vault_root / lesson.note_path).read_text(encoding="utf-8")
    assert "## Замечания" in text
    assert "web search failed: HTTP 503: search down" in text


async def test_samari_lab_and_weekly_review(
    settings: Settings,
    samari_db: Database,
    samari_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSamariAI()
    monkeypatch.setattr("radar.modules.samari.generator._make_client", lambda db: fake)
    lesson_handler = next(spec for spec in samari_module.handlers if spec.type == "samari.lesson")
    lab_handler = next(spec for spec in samari_module.handlers if spec.type == "samari.lab")
    review_handler = next(spec for spec in samari_module.handlers if spec.type == "samari.review")
    repo = SamariRepo(samari_db)

    await lesson_handler.run(
        _context(settings, samari_db, samari_module, clock=FakeClock(T0)),
        lesson_handler.payload_model.model_validate({}),
    )
    lesson = repo.get_lesson("lesson", "2026-12-21")
    assert lesson is not None
    saturday = datetime(2026, 12, 26, 7, 0, 0, tzinfo=UTC)  # 10:00 MSK
    await lab_handler.run(
        _context(settings, samari_db, samari_module, clock=FakeClock(saturday)),
        lab_handler.payload_model.model_validate({}),
    )
    lab = repo.get_lesson("lab", "2026-12-26")
    assert lab is not None
    assert lab.note_path == "samari/lab-2026-W52.md"
    assert lab.concept_ids == lesson.concept_ids
    lab_text = (settings.vault_root / lab.note_path).read_text(encoding="utf-8")
    assert lab_text.startswith("---\ntype: linux-lab\ngenerator: samari\n")
    assert "Только учебная среда" in lab_text
    assert "linux-lab" in lab_text
    assert "- [ ] Снапшот `linux-lab` сделан" in lab_text
    assert "### Шаг 1. Проверить систему" in lab_text
    assert "- [ ] Шаг выполнен" in lab_text
    assert "## Контрольные проверки" in lab_text
    assert [call["operation"] for call in fake.chat_calls] == ["samari_lesson", "samari_lab"]

    # Rerun of the lab is a no-op.
    await lab_handler.run(
        _context(
            settings, samari_db, samari_module, clock=FakeClock(saturday + timedelta(hours=1))
        ),
        lab_handler.payload_model.model_validate({}),
    )
    assert len(fake.chat_calls) == 2

    # Add a reaction on the lesson, scan it, then build the weekly review.
    lesson_file = settings.vault_root / lesson.note_path
    original = lesson_file.read_text(encoding="utf-8")
    lesson_file.write_text(
        original.replace("- [ ] 🟢 уже знаю", "- [x] 🟢 уже знаю"),
        encoding="utf-8",
    )
    scan_handler = next(spec for spec in samari_module.handlers if spec.type == "samari.scan")
    await scan_handler.run(
        _context(settings, samari_db, samari_module, clock=FakeClock(saturday)),
        scan_handler.payload_model.model_validate({}),
    )
    concept_states = {row.concept_id: row for row in repo.list_concepts()}
    assert concept_states[lesson.concept_ids[0]].state == "known"

    sunday = datetime(2026, 12, 27, 7, 0, 0, tzinfo=UTC)  # 10:00 MSK
    await review_handler.run(
        _context(settings, samari_db, samari_module, clock=FakeClock(sunday)),
        review_handler.payload_model.model_validate({}),
    )
    review = repo.get_lesson("review", "2026-12-27")
    assert review is not None
    assert review.note_path == "samari/week-2026-W52.md"
    review_text = (settings.vault_root / review.note_path).read_text(encoding="utf-8")
    assert "type: linux-week" in review_text
    assert "## Что прошли" in review_text
    assert "Из чего состоит Linux" in review_text
    assert "## Реакции" in review_text
    assert "🟢 уже знаю: 1" in review_text
    assert "## Освоено" in review_text
    # Weekly review is deterministic: no LLM calls.
    assert len(fake.chat_calls) == 2

    await review_handler.run(
        _context(settings, samari_db, samari_module, clock=FakeClock(sunday + timedelta(hours=1))),
        review_handler.payload_model.model_validate({}),
    )
    assert len(fake.chat_calls) == 2


async def test_samari_scan_updates_and_reverts_states(
    settings: Settings,
    samari_db: Database,
    samari_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSamariAI()
    monkeypatch.setattr("radar.modules.samari.generator._make_client", lambda db: fake)
    lesson_handler = next(spec for spec in samari_module.handlers if spec.type == "samari.lesson")
    scan_handler = next(spec for spec in samari_module.handlers if spec.type == "samari.scan")
    repo = SamariRepo(samari_db)
    await lesson_handler.run(
        _context(settings, samari_db, samari_module, clock=FakeClock(T0)),
        lesson_handler.payload_model.model_validate({}),
    )
    lesson = repo.get_lesson("lesson", "2026-12-21")
    assert lesson is not None and lesson.concept_ids
    concept_id = lesson.concept_ids[0]
    lesson_file = settings.vault_root / lesson.note_path
    original = lesson_file.read_text(encoding="utf-8")

    # A lab note with step checkboxes must not create reactions.
    lab_note = settings.vault_root / "samari" / "lab-2026-W52.md"
    lab_note.write_text(
        "---\ntype: linux-lab\nowner: module:samari\n---\n- [x] Шаг выполнен\n- [x] 🆕 новое\n",
        encoding="utf-8",
    )

    lesson_file.write_text(
        original.replace("- [ ] 🆕 новое", "- [x] 🆕 новое").replace(
            "- [ ] 🔥 сложно", "- [x] 🔥 сложно"
        ),
        encoding="utf-8",
    )
    ctx = _context(settings, samari_db, samari_module, clock=FakeClock(T0 + timedelta(hours=2)))
    await scan_handler.run(ctx, scan_handler.payload_model.model_validate({}))
    assert repo.load_reactions() == {lesson.note_path: {"new", "hard"}}
    row = next(r for r in repo.list_concepts() if r.concept_id == concept_id)
    assert row.state == "read"
    assert row.needs_review is True

    # Check "knew" wins and review flag clears.
    lesson_file.write_text(
        original.replace("- [ ] 🟢 уже знаю", "- [x] 🟢 уже знаю"),
        encoding="utf-8",
    )
    await scan_handler.run(ctx, scan_handler.payload_model.model_validate({}))
    assert repo.load_reactions() == {lesson.note_path: {"knew"}}
    row = next(r for r in repo.list_concepts() if r.concept_id == concept_id)
    assert row.state == "known"
    assert row.needs_review is False

    # Unchecking all boxes reverts the concept to unknown.
    lesson_file.write_text(original, encoding="utf-8")
    await scan_handler.run(ctx, scan_handler.payload_model.model_validate({}))
    assert repo.load_reactions() == {}
    row = next(r for r in repo.list_concepts() if r.concept_id == concept_id)
    assert row.state == "unknown"


def test_samari_bootstrap_and_archive_sources(
    settings: Settings,
    samari_db: Database,
    samari_module: Any,
    tmp_path: Path,
) -> None:
    modules_file = tmp_path / "modules.yaml"
    modules_file.write_text(
        "version: 1\nenabled: [ai, samari]\nconfig:\n  samari:\n    scan_interval_seconds: 600\n",
        encoding="utf-8",
    )
    cfg = settings.model_copy(update={"modules_file": modules_file})
    loaded = load_modules(cfg)
    assert loaded.names() == ("ai", "samari")
    registry = build_registry(loaded)
    assert registry.get("samari.lesson") is not None
    assert registry.get("samari.scan") is not None
    seed_schedules(samari_db, loaded.schedules(), now=T0)
    schedule = SchedulesRepo(samari_db).get("samari.lesson")
    assert schedule is not None
    assert schedule.owner == "module:samari"
    assert schedule.cron_expr == "30 8 * * 1-5"
    scan = SchedulesRepo(samari_db).get("samari.scan")
    assert scan is not None and scan.interval_seconds == 600

    # Archive retrieval uses raw_items_fts when available.
    with samari_db.write() as conn:
        conn.execute(
            "INSERT INTO sources (id, title, adapter, endpoint, poll_interval_seconds, "
            "created_at, updated_at) VALUES ('src', 'Src', 'rss', 'https://e.test/feed', 3600, ?, ?)",
            ("2026-12-21T00:00:00.000000Z", "2026-12-21T00:00:00.000000Z"),
        )
    RawItemsRepo(samari_db).upsert_entries(
        "src",
        [
            RawEntry(
                external_id="e1",
                url="https://e.test/linux",
                title="Linux kernel and userspace explained",
                summary="Linux kernel manages hardware; userspace runs programs.",
                author=None,
                published_at=T0,
                payload={"id": "e1"},
            )
        ],
        now=T0,
    )
    repo = SamariRepo(samari_db)
    repo.seed_concepts(load_knowledge(), now=T0)
    concept = next(r for r in repo.list_concepts() if r.concept_id == "boot-linux-architecture")
    found = archive_sources(samari_db, concept, limit=3)
    assert found and found[0].url == "https://e.test/linux"
