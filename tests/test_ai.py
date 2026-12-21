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
    assert cfg.web_search_provider == "opencode"
    assert cfg.searxng_base_url == "http://searxng:8080"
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
        {"web_search_provider": "bing"},
        {"searxng_base_url": "ftp://searxng:8080"},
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


async def test_ai_client_chat_strong_model_and_json_extraction(
    ai_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append((str(request.url), payload, dict(request.headers)))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '```json\n{"answer": "ok", "n": 2}\n```',
                        }
                    }
                ],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
            },
        )

    config = AiConfig(
        base_url="https://ai.test",
        strong_model="test-strong",
        strong_input_price_per_million=1.32,
        strong_output_price_per_million=3.96,
    )
    client = AiClient(config, ai_db, module="deepmod", transport=httpx.MockTransport(handler))
    assert client.is_configured is True
    outcome = await client.chat(
        system_prompt="system prompt",
        user_content="user prompt",
        mode="strong",
        operation="deep_writer",
        max_output_tokens=4000,
        now=T0,
    )
    assert outcome.error is None
    assert outcome.content is not None
    assert outcome.prompt_tokens == 1000
    assert outcome.completion_tokens == 500
    assert outcome.cost_usd == pytest.approx((1000 * 1.32 + 500 * 3.96) / 1e6)
    assert len(calls) == 1
    url, payload, headers = calls[0]
    assert url == "https://ai.test/chat/completions"
    assert headers["user-agent"] == "Radar/0.1.0"
    assert headers["x-opencode-session"].startswith("radar-deepmod-")
    assert payload["model"] == "test-strong"
    assert payload["max_tokens"] == 4000
    with ai_db.read() as conn:
        row = conn.execute("SELECT * FROM mod_ai_calls WHERE operation = 'deep_writer'").fetchone()
    assert row is not None
    assert row["model"] == "test-strong"
    assert row["ok"] == 1
    assert row["cost_usd"] == pytest.approx(outcome.cost_usd)

    # Missing key disables chat and web_search without any network calls.
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    assert client.is_configured is False
    skipped = await client.chat(system_prompt="s", user_content="u", now=T0)
    assert skipped.skipped_reason == "no_api_key"
    assert skipped.content is None
    web_skipped = await client.web_search("query", now=T0)
    assert web_skipped.skipped_reason == "no_api_key"
    assert web_skipped.results == ()


async def test_ai_client_web_search_results_errors_and_budget(
    ai_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append((str(request.url), payload, dict(request.headers)))
        if payload["query"] == "off":
            return httpx.Response(403, text="web search disabled")
        return httpx.Response(
            200,
            json={
                "providerID": "opencode",
                "results": [
                    {
                        "url": "https://example.com/a",
                        "title": "Example A",
                        "content": "Passage A",
                        "time": {"published": 1760054400000},
                    },
                    {"url": "   ", "title": "skip me"},
                    {"url": "https://example.com/b", "content": "No title"},
                ],
            },
        )

    config = AiConfig(
        base_url="https://ai.test",
        console_api_base="https://console.test/api/",
        web_search_price_usd=0.01,
    )
    client = AiClient(config, ai_db, module="deepmod", transport=httpx.MockTransport(handler))
    outcome = await client.web_search("latest release", operation="deep_web", now=T0)
    assert outcome.error is None
    assert outcome.cost_usd == 0.01
    assert len(outcome.results) == 2
    first = outcome.results[0]
    assert first.url == "https://example.com/a"
    assert first.title == "Example A"
    assert first.content == "Passage A"
    assert first.published_at is not None
    assert first.published_at.year == 2025
    assert outcome.results[1].title is None
    url, payload, headers = calls[0]
    assert url == "https://console.test/api/websearch"
    assert payload == {"query": "latest release"}
    assert headers["authorization"] == "Bearer test-key"
    with ai_db.read() as conn:
        row = conn.execute(
            "SELECT * FROM mod_ai_calls WHERE model = 'opencode-websearch'"
        ).fetchone()
    assert row is not None
    assert row["ok"] == 1
    assert row["cost_usd"] == pytest.approx(0.01)

    error_outcome = await client.web_search("off", now=T0)
    assert error_outcome.results == ()
    assert error_outcome.error is not None and "HTTP 403" in error_outcome.error

    invalid = await client.web_search("x" * 501, now=T0)
    assert invalid.error is not None and "500" in invalid.error

    # The recorded $0.01 search counts toward the daily budget.
    limited = AiClient(
        AiConfig(base_url="https://ai.test", daily_budget_usd=0.005),
        ai_db,
        module="deepmod",
        transport=httpx.MockTransport(handler),
    )
    budget = await limited.web_search("another query", now=T0)
    assert budget.skipped_reason == "budget_exceeded"
    assert budget.results == ()


async def test_ai_client_searxng_web_search_without_api_key(
    ai_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    calls: list[tuple[str, dict[str, str], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((str(request.url), dict(request.url.params), dict(request.headers)))
        return httpx.Response(
            200,
            json={
                "query": "Proxmox VE 9.3",
                "results": [
                    {
                        "url": "https://forum.proxmox.com/threads/9-3",
                        "title": "Proxmox VE 9.3 released",
                        "content": "Release notes and known issues.",
                        "publishedDate": "2026-12-20T12:30:00Z",
                    },
                    {
                        "url": "https://example.com/no-title",
                        "content": "No title and bad date",
                        "publishedDate": "not-a-date",
                    },
                    {"url": "   ", "title": "skip"},
                    "not-a-dict",
                ],
            },
        )

    config = AiConfig(
        base_url="https://ai.test",
        web_search_provider="searxng",
        searxng_base_url="http://searxng:8080/",
        daily_budget_usd=0.000001,
    )
    client = AiClient(config, ai_db, module="deepmod", transport=httpx.MockTransport(handler))
    assert client.is_configured is False
    outcome = await client.web_search("Proxmox VE 9.3", operation="deep_web", now=T0)
    assert outcome.error is None
    assert outcome.cost_usd == 0.0
    assert len(calls) == 1
    url, params, headers = calls[0]
    assert url.startswith("http://searxng:8080/search?")
    assert params["q"] == "Proxmox VE 9.3"
    assert params["format"] == "json"
    assert headers["user-agent"] == "Radar/0.1.0"
    assert len(outcome.results) == 2
    first = outcome.results[0]
    assert first.url == "https://forum.proxmox.com/threads/9-3"
    assert first.title == "Proxmox VE 9.3 released"
    assert first.content == "Release notes and known issues."
    assert first.published_at is not None and first.published_at.tzinfo is not None
    second = outcome.results[1]
    assert second.title is None
    assert second.published_at is None
    with ai_db.read() as conn:
        row = conn.execute(
            "SELECT * FROM mod_ai_calls WHERE model = 'searxng-websearch'"
        ).fetchone()
    assert row is not None
    assert row["ok"] == 1
    assert row["cost_usd"] == 0.0
    assert row["operation"] == "deep_web"

    # HTTP errors and malformed payloads degrade to an error outcome and are logged.
    def error_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(503, text="engine overloaded")

    failing = AiClient(
        config, ai_db, module="deepmod", transport=httpx.MockTransport(error_handler)
    )
    failed = await failing.web_search("query", now=T0)
    assert failed.results == ()
    assert failed.error is not None and "HTTP 503" in failed.error
    with ai_db.read() as conn:
        bad_row = conn.execute(
            "SELECT * FROM mod_ai_calls WHERE model = 'searxng-websearch' AND ok = 0"
        ).fetchone()
    assert bad_row is not None and "HTTP 503" in str(bad_row["error"])

    def invalid_json(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, text="<html>not json</html>")

    invalid = AiClient(config, ai_db, module="deepmod", transport=httpx.MockTransport(invalid_json))
    invalid_outcome = await invalid.web_search("query", now=T0)
    assert invalid_outcome.error is not None and "invalid JSON" in invalid_outcome.error

    def no_results(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"query": "q"})

    missing = AiClient(config, ai_db, module="deepmod", transport=httpx.MockTransport(no_results))
    missing_outcome = await missing.web_search("query", now=T0)
    assert missing_outcome.error is not None and "missing results list" in missing_outcome.error

    invalid_query = await client.web_search("x" * 501, now=T0)
    assert invalid_query.error is not None and "500" in invalid_query.error
