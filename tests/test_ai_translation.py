from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx

from radar.ai.client import AiClient
from radar.ai.config import AiConfig
from radar.core.db import Database
from radar.core.migrations import apply_pending
from radar.modules.ai import build as build_ai
from radar.modules.brief import build as build_brief
from radar.modules.brief.config import BriefConfig
from radar.modules.brief.repository import BriefStory, StackAction, StackPatch
from radar.modules.brief.selection import build_brief_content
from radar.modules.brief.translation import plain_excerpt, translate_brief_inputs
from radar.modules.brief.weekly import (
    WeeklyContent,
    WeeklyReaction,
    WeeklyStackAlert,
    WeeklyStory,
    _translate_weekly_content,
)

T0 = datetime(2026, 12, 21, 4, 0, 0, tzinfo=UTC)


def _ai_db(database: Database, tmp_path: Path) -> Database:
    module = build_ai({})
    assert module.migrations_dir is not None
    apply_pending(database, module.migrations_dir, scope="module:ai")
    brief = build_brief({})
    assert brief.migrations_dir is not None
    apply_pending(database, brief.migrations_dir, scope="module:brief")
    # Ensure the SQLite file exists even if nothing else is applied.
    assert database.path.is_file()
    assert tmp_path.is_dir()
    return database


def _client(db: Database, monkeypatch, requests_seen: list[dict[str, object]]) -> AiClient:
    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests_seen.append(payload)
        user_payload = json.loads(payload["messages"][1]["content"])
        translations = {item["id"]: "RU:" + item["text"] for item in user_payload["items"]}
        content = json.dumps({"translations": translations}, ensure_ascii=False)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 30},
            },
        )

    return AiClient(
        AiConfig(base_url="https://ai.test"),
        db,
        module="brief",
        transport=httpx.MockTransport(handler),
    )


def _story() -> BriefStory:
    return BriefStory(
        story_id=1,
        story_key="story-key-1",
        title="OpenAI releases GPT-5.1",
        url="https://example.com/gpt51",
        source_id="src",
        topic_id="ai-models",
        topic_label="Модели и релизы AI",
        contour="ai",
        language="en",
        first_seen_at=T0,
        last_seen_at=T0,
        item_count=2,
        unique_item_count=2,
        duplicate_count=0,
        source_count=2,
        score=73.4,
        velocity=0.1,
        primary_text=(
            "OpenAI announced GPT-5.1 with stronger reasoning capabilities "
            "and benchmark results for developers."
        ),
        topic_trend_score=70.0,
        topic_zscore=1.5,
        topic_acceleration=0.5,
    )


def _action() -> StackAction:
    return StackAction(
        alert_id=1,
        item_name="Proxmox VE",
        item_version="9.3.1",
        contour="homelab",
        kind="regression",
        severity="act",
        title="Proxmox VE kernel regression",
        url="https://forum.proxmox.com/threads/regression",
        reason="возможная регрессия или известная проблема",
        installed_version="9.3.1",
        candidate_version=None,
        published_at=T0,
    )


def _patch() -> StackPatch:
    return StackPatch(
        alert_id=2,
        item_name="Proxmox VE",
        title="Proxmox VE security patch",
        url="https://forum.proxmox.com/threads/patch",
        reason="обновление безопасности / патч",
        published_at=T0,
    )


async def test_translate_brief_inputs_translates_stories_actions_and_patches(
    database: Database,
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    db = _ai_db(database, tmp_path)
    requests_seen: list[dict[str, object]] = []
    client = _client(db, monkeypatch, requests_seen)
    config = BriefConfig(excerpt_chars=180)

    stories, actions, plan, patches, report = await translate_brief_inputs(
        db,
        stories=[_story()],
        stack_actions=(_action(),),
        stack_plan=(),
        stack_patches=(_patch(),),
        config=config,
        now=T0,
        client=client,
    )
    assert report.error is None
    assert report.translated_count == 4
    assert len(requests_seen) == 1
    assert stories[0].title == "RU:OpenAI releases GPT-5.1"
    assert stories[0].primary_text.startswith("RU:OpenAI announced GPT-5.1")
    assert stories[0].url == "https://example.com/gpt51"
    assert actions[0].title == "RU:Proxmox VE kernel regression"
    assert patches[0].title == "RU:Proxmox VE security patch"
    assert plan == ()

    content = build_brief_content(
        stories,
        now=T0,
        config=config,
        stack_actions=actions,
        stack_plan=plan,
        stack_patches=patches,
        stack_inventory_present=True,
    )
    assert content.ai[0].link_md.startswith(
        "[RU:OpenAI releases GPT-5.1](<https://example.com/gpt51>)"
    )
    assert "RU:OpenAI announced GPT-5.1" in content.ai[0].excerpt
    assert content.stack_actions[0].link_md.startswith("[RU:Proxmox VE kernel regression](<")
    assert content.patches[0].startswith("[RU:Proxmox VE security patch](<")

    # Cached second call goes through the client but performs no HTTP request.
    _, _, _, _, report2 = await translate_brief_inputs(
        db,
        stories=[_story()],
        stack_actions=(_action(),),
        stack_plan=(),
        stack_patches=(_patch(),),
        config=config,
        now=T0,
        client=client,
    )
    assert report2.cached_count == 4
    assert report2.translated_count == 0
    assert len(requests_seen) == 1

    # Boilerplate/short excerpts are not sent to the model.
    assert plain_excerpt("Comments", 180) == ""
    assert plain_excerpt("Short text", 180) == ""


async def test_translate_brief_inputs_without_api_key_keeps_originals(
    database: Database,
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    db = _ai_db(database, tmp_path)
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.delenv("RADAR_AI_CONFIG", raising=False)
    story = _story()
    stories, actions, plan, patches, report = await translate_brief_inputs(
        db,
        stories=[story],
        stack_actions=(_action(),),
        stack_plan=(),
        stack_patches=(_patch(),),
        config=BriefConfig(),
        now=T0,
    )
    assert stories == [story]
    assert actions[0].title == "Proxmox VE kernel regression"
    assert plan == ()
    assert patches[0].title == "Proxmox VE security patch"
    assert report.skipped_reason == "no_api_key"


async def test_translate_weekly_content_rebuilds_links(
    database: Database,
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    db = _ai_db(database, tmp_path)

    async def fake_translate(
        db_arg: Database,
        texts: list[str],
        *,
        config: BriefConfig,
        now: datetime,
        operation: str = "translate_brief",
        client: AiClient | None = None,
    ) -> tuple[dict[str, str], object]:
        del db_arg, config, now, operation, client
        return {text: "RU:" + text for text in texts}, object()

    monkeypatch.setattr(
        "radar.modules.brief.weekly.translate_texts_with_brief_ai",
        fake_translate,
    )
    content = WeeklyContent(
        week_label="2026-W52",
        date_range="21 декабря 2026 — 27 декабря 2026",
        stories=(
            WeeklyStory(
                story_key="k1",
                title="OpenAI releases GPT-5.1",
                url="https://example.com/gpt51",
                link_md="[OpenAI releases GPT-5.1](<https://example.com/gpt51>)",
                meta="2 источника",
            ),
        ),
        risers=(),
        fallers=(),
        stack_alerts=(
            WeeklyStackAlert(
                severity="act",
                icon="🔴",
                title="Proxmox VE kernel regression",
                url="https://forum.proxmox.com/threads/regression",
                link_md="[Proxmox VE kernel regression](<https://forum.proxmox.com/threads/regression>)",
                reason="регрессия",
                meta="Proxmox VE",
            ),
        ),
        reaction_counts={},
        reactions=(
            WeeklyReaction(
                icon="✅",
                title="OpenAI releases GPT-5.1",
                url="https://example.com/gpt51",
                link_md="[OpenAI releases GPT-5.1](<https://example.com/gpt51>)",
                meta="`up` · 2026-12-22.md",
            ),
        ),
        has_content=True,
    )
    translated, _ = await _translate_weekly_content(
        db,
        content,
        config=BriefConfig(),
        now=T0,
    )
    assert translated.stories[0].title == "RU:OpenAI releases GPT-5.1"
    assert translated.stories[0].link_md == (
        "[RU:OpenAI releases GPT-5.1](<https://example.com/gpt51>)"
    )
    assert translated.stack_alerts[0].title == "RU:Proxmox VE kernel regression"
    assert translated.stack_alerts[0].link_md.startswith("[RU:Proxmox VE kernel regression](<")
    assert translated.reactions[0].title == "RU:OpenAI releases GPT-5.1"
    assert translated.reactions[0].link_md.startswith("[RU:OpenAI releases GPT-5.1](<")
