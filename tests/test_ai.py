from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError

from radar.ai.client import AiClient
from radar.ai.config import AiConfig, load_ai_config
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.migrations import apply_pending
from radar.modules.ai import build as build_ai

T0 = datetime(2026, 12, 21, 4, 0, 0, tzinfo=UTC)
REPO_ROOT = Path(__file__).resolve().parents[1]
AI_MODULE = REPO_ROOT / "src" / "radar" / "modules" / "ai"


@pytest.fixture
def ai_db(database: Database) -> Database:
    module = build_ai({})
    assert module.migrations_dir is not None
    apply_pending(database, module.migrations_dir, scope="module:ai")
    return database


def test_ai_config_defaults_validation_and_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AiConfig()
    assert cfg.enabled is True
    assert cfg.base_url == "https://opencode.ai/inference/go/openai/v1"
    assert cfg.api_key_env == "OPENCODE_API_KEY"
    assert cfg.fast_model == "deepseek-v4.1-flash"
    assert cfg.strong_model == "deepseek-v4-pro"
    assert cfg.user_agent == "Radar/0.1.0"
    assert cfg.session_header == "x-opencode-session"
    assert cfg.monthly_budget_usd == 10.0
    assert cfg.daily_budget_usd == 1.0
    assert cfg.max_output_tokens == 8000
    assert cfg.model_for("fast") == "deepseek-v4.1-flash"
    assert cfg.model_for("strong") == "deepseek-v4-pro"
    assert cfg.prices_for("fast") == (0.30, 1.20)
    assert cfg.prices_for("strong") == (1.32, 3.96)

    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    assert cfg.api_key() is None
    monkeypatch.setenv("OPENCODE_API_KEY", "  secret-test-key  ")
    assert cfg.api_key() == "secret-test-key"

    for bad in (
        {"unknown": 1},
        {"base_url": "ftp://example.com"},
        {"api_key_env": "bad-name"},
        {"session_header": "bad header"},
        {"user_agent": " "},
        {"monthly_budget_usd": -1},
        {"daily_budget_usd": -1},
        {"max_output_tokens": 10},
        {"timeout_seconds": 0},
    ):
        with pytest.raises(ValidationError):
            AiConfig.model_validate(bad)

    # Missing file in the test cwd uses safe defaults (API key still from env).
    monkeypatch.delenv("RADAR_AI_CONFIG", raising=False)
    default = load_ai_config()
    assert default.fast_model == "deepseek-v4.1-flash"
    assert default.api_key() == "secret-test-key"

    config_path = tmp_path / "ai.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "enabled": True,
                "base_url": "https://ai.test/",
                "fast_model": "test-fast",
                "strong_model": "test-strong",
                "monthly_budget_usd": 5,
            }
        ),
        encoding="utf-8",
    )
    loaded = load_ai_config(config_path)
    assert loaded.base_url == "https://ai.test"
    assert loaded.fast_model == "test-fast"
    assert loaded.monthly_budget_usd == 5.0

    bad_path = tmp_path / "bad.yaml"
    bad_path.write_text("version: 1\nbase_url: nope\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid AI config"):
        load_ai_config(bad_path)


def _chat_response(
    translations: dict[str, str],
    *,
    prompt_tokens: int = 100,
    completion_tokens: int = 50,
) -> httpx.Response:
    content = json.dumps({"translations": translations}, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            },
        },
    )


def _echo_transport(
    calls: list[tuple[str, dict[str, Any], dict[str, str]]],
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append((str(request.url), payload, dict(request.headers)))
        user_payload = json.loads(payload["messages"][1]["content"])
        translations = {item["id"]: f"RU:{item['text']}" for item in user_payload["items"]}
        return _chat_response(translations)

    return httpx.MockTransport(handler)


async def test_ai_client_translates_caches_and_logs_cost(
    ai_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    config = AiConfig(
        base_url="https://ai.test",
        fast_model="test-fast",
        fast_input_price_per_million=0.30,
        fast_output_price_per_million=1.20,
    )
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
    client = AiClient(config, ai_db, module="testmod", transport=_echo_transport(calls))

    first = await client.translate_texts(["Hello", "World"], now=T0)
    assert first.translations == {"Hello": "RU:Hello", "World": "RU:World"}
    assert first.cached_count == 0
    assert first.translated_count == 2
    assert first.error is None
    assert len(calls) == 1
    url, payload, headers = calls[0]
    assert url == "https://ai.test/chat/completions"
    assert headers["authorization"] == "Bearer test-key"
    assert headers["user-agent"] == "Radar/0.1.0"
    assert headers["x-opencode-session"].startswith("radar-testmod-")
    assert payload["model"] == "test-fast"
    assert payload["temperature"] == 0
    assert "Translate" in payload["messages"][0]["content"]

    with ai_db.read() as conn:
        calls_rows = conn.execute("SELECT * FROM mod_ai_calls").fetchall()
        cache_rows = conn.execute("SELECT * FROM mod_ai_translations").fetchall()
    assert len(calls_rows) == 1
    assert calls_rows[0]["ok"] == 1
    assert calls_rows[0]["prompt_tokens"] == 100
    assert calls_rows[0]["completion_tokens"] == 50
    assert calls_rows[0]["cost_usd"] == pytest.approx((100 * 0.30 + 50 * 1.20) / 1e6)
    assert len(cache_rows) == 2

    # Repeated texts are served from cache without an HTTP request.
    second = await client.translate_texts(["Hello", "World"], now=T0)
    assert second.translations == {"Hello": "RU:Hello", "World": "RU:World"}
    assert second.cached_count == 2
    assert second.translated_count == 0
    assert len(calls) == 1

    # Only the missing text is sent to the API; cached texts come back too.
    third = await client.translate_texts(["Hello", "New"], now=T0)
    assert third.translations == {"Hello": "RU:Hello", "New": "RU:New"}
    assert third.cached_count == 1
    assert third.translated_count == 1
    assert len(calls) == 2
    user_payload = json.loads(calls[1][1]["messages"][1]["content"])
    assert user_payload["items"] == [{"id": "0", "text": "New"}]


async def test_ai_client_budget_and_fallback_paths(
    ai_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No key => skipped without any HTTP call.
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    no_key = AiClient(AiConfig(), ai_db, module="testmod")
    skipped = await no_key.translate_texts(["Hello"], now=T0)
    assert skipped.skipped_reason == "no_api_key"
    assert skipped.translations == {}

    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    calls = 0

    def http_error(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(502, text="bad gateway")

    client = AiClient(
        AiConfig(base_url="https://ai.test"),
        ai_db,
        module="testmod",
        transport=httpx.MockTransport(http_error),
    )
    failed = await client.translate_texts(["Hello"], now=T0)
    assert failed.translations == {}
    assert failed.error is not None and "HTTP 502" in failed.error
    assert calls == 1
    with ai_db.read() as conn:
        row = conn.execute("SELECT * FROM mod_ai_calls WHERE ok = 0").fetchone()
    assert row is not None and "HTTP 502" in str(row["error"])

    def malformed(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "this is not JSON"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    malformed_client = AiClient(
        AiConfig(base_url="https://ai.test"),
        ai_db,
        module="testmod",
        transport=httpx.MockTransport(malformed),
    )
    bad_json = await malformed_client.translate_texts(["Hello"], now=T0)
    assert bad_json.translations == {}
    assert bad_json.error is not None and "invalid translation JSON" in bad_json.error

    # Budget check stops calls before hitting the network.
    calls = 0
    limited = AiClient(
        AiConfig(base_url="https://ai.test", daily_budget_usd=0.000001),
        ai_db,
        module="testmod",
        transport=_echo_transport([]),
    )
    budget_outcome = await limited.translate_texts(["Fresh text"], now=T0)
    assert budget_outcome.skipped_reason == "budget_exceeded"
    assert budget_outcome.translations == {}


async def test_ai_core_boundary_has_no_ai_imports() -> None:
    forbidden_modules = {"radar.ai", "openai", "trafilatura", "torch", "fastembed"}
    for path in sorted((REPO_ROOT / "src" / "radar" / "core").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in forbidden_modules or alias.name.startswith("radar.ai"):
                        raise AssertionError(f"{path} imports {alias.name}")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (node.module in forbidden_modules or node.module.startswith("radar.ai"))
            ):
                raise AssertionError(f"{path} imports {node.module}")

    module = build_ai({})
    assert module.name == "ai"
    assert module.migrations_dir is not None
    assert (module.migrations_dir / "0001_ai_init.sql").is_file()
    assert (AI_MODULE / "__init__.py").is_file()
