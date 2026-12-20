from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from radar.app import create_app
from radar.core.constants import HEARTBEAT_KEY
from radar.core.db import Database
from radar.core.repositories.kv import KvRepo
from radar.core.timeutil import format_utc, now_utc

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    vault = tmp_path / "vault"
    vault.mkdir()
    data = tmp_path / "data"
    monkeypatch.setenv("RADAR_DATA_DIR", str(data))
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(vault))
    monkeypatch.setenv("RADAR_MIGRATIONS_DIR", str(MIGRATIONS_DIR))
    monkeypatch.setenv("RADAR_WORKER_ID", "test-worker")
    return {"data": str(data), "vault": str(vault)}


def _invoke(args: list[str]) -> Any:
    runner = CliRunner()
    return runner.invoke(create_app(), args)


def test_help_shows_core_commands() -> None:
    result = _invoke(["--help"])
    assert result.exit_code == 0
    for word in ("config", "db", "doctor", "health"):
        assert word in result.output


def test_db_upgrade_is_idempotent(cli_env: dict[str, str]) -> None:
    first = _invoke(["db", "upgrade"])
    assert first.exit_code == 0, first.output
    assert "Applied 1 migration(s)" in first.output
    assert (Path(cli_env["data"]) / "radar.db").is_file()

    second = _invoke(["db", "upgrade"])
    assert second.exit_code == 0, second.output
    assert "up to date" in second.output


def test_db_status_text_and_json(cli_env: dict[str, str]) -> None:
    before = _invoke(["db", "status", "--json"])
    assert before.exit_code == 0, before.output
    before_payload = json.loads(before.output)
    assert before_payload["exists"] is False
    assert before_payload["current"] is False
    assert before_payload["pending"] == [1]

    assert _invoke(["db", "upgrade"]).exit_code == 0

    after = _invoke(["db", "status", "--json"])
    assert after.exit_code == 0, after.output
    after_payload = json.loads(after.output)
    assert after_payload["exists"] is True
    assert after_payload["current"] is True
    assert after_payload["pending"] == []
    assert after_payload["unknown"] == []
    assert [entry["version"] for entry in after_payload["applied"]] == [1]

    text = _invoke(["db", "status"])
    assert text.exit_code == 0, text.output
    assert "current: True" in text.output
    assert "applied: 1" in text.output


def test_doctor_and_health(cli_env: dict[str, str]) -> None:
    before = _invoke(["doctor", "--json"])
    assert before.exit_code == 1
    before_checks = {check["name"]: check for check in json.loads(before.output)}
    assert before_checks["database"]["status"] == "error"

    assert _invoke(["db", "upgrade"]).exit_code == 0

    doctor = _invoke(["doctor", "--json"])
    assert doctor.exit_code == 0, doctor.output
    checks = {check["name"]: check for check in json.loads(doctor.output)}
    assert checks["database"]["status"] == "ok"
    assert checks["wal"]["status"] == "ok"
    assert checks["schema"]["status"] == "ok"
    assert checks["vault"]["status"] == "ok"
    assert checks["heartbeat"]["status"] == "warning"
    assert checks["jobs"]["status"] == "ok"
    assert all(check["status"] in {"ok", "warning"} for check in checks.values())

    text = _invoke(["doctor"])
    assert text.exit_code == 0, text.output
    assert "[OK] schema:" in text.output

    no_heartbeat = _invoke(["health"])
    assert no_heartbeat.exit_code == 1
    assert "FAIL] heartbeat" in no_heartbeat.output

    db = Database(Path(cli_env["data"]) / "radar.db")
    now = now_utc()
    KvRepo(db).set_json(HEARTBEAT_KEY, format_utc(now), now=now)

    health = _invoke(["health"])
    assert health.exit_code == 0, health.output
    assert "schema" in health.output

    shutil.rmtree(cli_env["vault"])
    failed_health = _invoke(["health"])
    assert failed_health.exit_code == 1
    assert "FAIL] vault" in failed_health.output


def test_doctor_fails_on_missing_vault(
    cli_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(tmp_path / "absent-vault"))

    result = _invoke(["doctor", "--json"])
    assert result.exit_code == 1
    checks = {check["name"]: check for check in json.loads(result.output)}
    assert checks["vault"]["status"] == "error"
    assert "does not exist" in checks["vault"]["detail"]


def test_config_show_outputs_json(cli_env: dict[str, str]) -> None:
    result = _invoke(["config", "show"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["data_dir"] == cli_env["data"]
    assert payload["vault_root"] == cli_env["vault"]
    assert payload["timezone"] == "Europe/Moscow"
    assert payload["concurrency"]["fetch"] == 4
    assert "github_token" not in payload


def test_global_log_level_and_env_file_options(cli_env: dict[str, str], tmp_path: Path) -> None:
    with_level = _invoke(["--log-level", "DEBUG", "config", "show"])
    assert with_level.exit_code == 0, with_level.output
    assert json.loads(with_level.output)["log_level"] == "DEBUG"

    env_file = tmp_path / "custom.env"
    env_file.write_text("RADAR_TIMEZONE=UTC\n", encoding="utf-8")
    with_env_file = _invoke(["--env-file", str(env_file), "config", "show"])
    assert with_env_file.exit_code == 0, with_env_file.output
    assert json.loads(with_env_file.output)["timezone"] == "UTC"

    bad_level = _invoke(["--log-level", "TRACE", "config", "show"])
    assert bad_level.exit_code == 1


def test_config_error_exits_with_code_1(
    cli_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RADAR_TIMEZONE", "Mars/Phobos")
    result = _invoke(["config", "show"])
    assert result.exit_code == 1
    assert "Configuration error" in result.output
