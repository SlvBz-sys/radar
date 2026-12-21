from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from radar.app import create_app
from radar.core.collect.config import SourcesFile
from radar.core.collect.fetch import source_poll_schedule_id
from radar.core.collect.vault_sources import render_sources_note
from radar.core.db import Database
from radar.core.repositories.schedules import SchedulesRepo
from radar.core.repositories.sources import SourcesRepo
from radar.core.timeutil import now_utc

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"

LOCAL_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Local</title><link>http://127.0.0.1</link>
<description>d</description>
<item><title>Local post</title><link>http://127.0.0.1/post-1</link>
<guid isPermaLink="false">local-1</guid><description>Local summary</description>
<pubDate>Sun, 20 Dec 2026 07:00:00 GMT</pubDate></item>
</channel></rss>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/rss+xml")
        self.send_header("ETag", '"local-etag"')
        self.send_header("Content-Length", str(len(LOCAL_RSS)))
        self.end_headers()
        self.wfile.write(LOCAL_RSS)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextmanager
def _rss_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}/feed"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    vault = tmp_path / "vault"
    vault.mkdir()
    data = tmp_path / "data"
    sources_file = tmp_path / "sources.yaml"
    monkeypatch.setenv("RADAR_DATA_DIR", str(data))
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(vault))
    monkeypatch.setenv("RADAR_MIGRATIONS_DIR", str(MIGRATIONS_DIR))
    monkeypatch.setenv("RADAR_SOURCES_FILE", str(sources_file))
    monkeypatch.setenv("RADAR_WORKER_ID", "test-worker")
    return {
        "data": str(data),
        "vault": str(vault),
        "sources_file": str(sources_file),
    }


def _invoke(args: list[str]):  # type: ignore[no-untyped-def]
    return CliRunner().invoke(create_app(), args)


def _write_sources(cli_env: dict[str, str], sources: list[dict[str, Any]]) -> None:
    parsed = SourcesFile.model_validate({"version": 1, "sources": sources})
    note = Path(cli_env["vault"]) / "_sources.md"
    note.write_text(render_sources_note(parsed), encoding="utf-8")


def _rss(endpoint: str = "https://example.com/feed", *, source_id: str = "hn") -> dict[str, Any]:
    return {
        "id": source_id,
        "title": "Example feed",
        "adapter": "rss",
        "endpoint": endpoint,
        "poll_interval": "30m",
        "tags": ["ai"],
        "enabled": True,
    }


def test_sources_sync_list_enable_and_errors(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    _write_sources(cli_env, [_rss()])

    synced = _invoke(["sources", "sync"])
    assert synced.exit_code == 0, synced.output
    assert "created=1 updated=0 disabled=0 unchanged=0" in synced.output

    listed = _invoke(["sources", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    payload = json.loads(listed.output)
    assert len(payload) == 1
    source = payload[0]
    assert source["id"] == "hn"
    assert source["adapter"] == "rss"
    assert source["endpoint"] == "https://example.com/feed"
    assert source["poll_interval_seconds"] == 1800
    assert source["tags"] == ["ai"]
    assert source["enabled"] is True
    assert source["status"] == "ok"
    assert source["etag"] is None

    text = _invoke(["sources", "list"])
    assert text.exit_code == 0
    assert "hn\tok\tenabled\trss" in text.output

    again = _invoke(["sources", "sync"])
    assert again.exit_code == 0
    assert "created=0 updated=0 disabled=0 unchanged=1" in again.output

    # Simulate a permanently dead source and disabled schedule, then recover via CLI.
    db = Database(Path(cli_env["data"]) / "radar.db")
    now = now_utc()
    SourcesRepo(db).record_failure("hn", error="HTTP 404", status="dead", now=now)
    SchedulesRepo(db).set_enabled(source_poll_schedule_id("hn"), False, now=now)
    assert _invoke(["sources", "enable", "hn"]).exit_code == 0
    recovered = SourcesRepo(db).get("hn")
    assert recovered is not None
    assert recovered.enabled is True
    assert recovered.status == "ok"
    assert recovered.consecutive_failures == 0
    assert recovered.last_error is None
    schedule = SchedulesRepo(db).get(source_poll_schedule_id("hn"))
    assert schedule is not None and schedule.enabled is True

    missing = _invoke(["sources", "enable", "missing"])
    assert missing.exit_code == 1
    assert "Source not found" in missing.output

    # Invalid note: non-zero exit, existing DB state untouched.
    note = Path(cli_env["vault"]) / "_sources.md"
    note.write_text(
        "<!-- radar:sources:start -->\n```yaml\n"
        "version: 1\nsources:\n"
        "  - {id: hn, title: X, adapter: rss, endpoint: 'https://e.example/f', poll_interval: 1m}\n"
        "```\n<!-- radar:sources:end -->\n",
        encoding="utf-8",
    )
    invalid = _invoke(["sources", "sync"])
    assert invalid.exit_code == 1
    assert "Sources sync failed" in invalid.output
    unchanged = SourcesRepo(db).get("hn")
    assert unchanged is not None and unchanged.endpoint == "https://example.com/feed"

    note.unlink()
    missing_file = _invoke(["sources", "sync"])
    assert missing_file.exit_code == 1
    assert "Sources note not found" in missing_file.output


def test_sources_test_cli_is_dry_run(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    with _rss_server() as endpoint:
        _write_sources(cli_env, [_rss(endpoint=endpoint)])
        assert _invoke(["sources", "sync"]).exit_code == 0

        result = _invoke(["sources", "test", "hn"])
        assert result.exit_code == 0, result.output
        assert "fetched 1 entries" in result.output
        assert "Local post" in result.output
        assert "http://127.0.0.1" in result.output

        db = Database(Path(cli_env["data"]) / "radar.db")
        source = SourcesRepo(db).get("hn")
        assert source is not None
        assert source.etag is None  # dry run does not update runtime state
        assert source.last_success_at is None
        with db.read() as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM raw_items").fetchone()
            assert count is not None and count["n"] == 0

        missing = _invoke(["sources", "test", "missing"])
        assert missing.exit_code == 1
        assert "Source test failed" in missing.output
