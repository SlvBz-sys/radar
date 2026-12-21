from __future__ import annotations

import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from radar.core.config import Settings, load_modules_file
from radar.core.errors import ConfigError


def test_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.data_dir == Path("/data")
    assert settings.db_path is None
    assert settings.resolved_db_path == Path("/data/radar.db")
    assert settings.resolved_backup_dir == Path("/data/backups")
    assert settings.vault_root == Path("/vault")
    assert settings.migrations_dir == Path("migrations")
    assert settings.sources_note == Path("_sources.md")
    assert settings.resolved_sources_note == Path("/vault/_sources.md")
    assert settings.sources_sync_seconds == 60
    assert settings.timezone == "Europe/Moscow"
    assert settings.log_level == "INFO"
    assert settings.http_timeout_seconds == 20.0
    assert settings.http_connect_timeout_seconds == 5.0
    assert settings.http_max_bytes == 5 * 1024 * 1024
    assert settings.http_max_redirects == 5
    assert settings.http_per_host_concurrency == 2
    assert settings.http_global_concurrency == 8
    assert settings.scheduler_tick_seconds == 15.0
    assert settings.job_retention_days == 90
    assert settings.backup_keep == 7
    assert settings.worker_id
    assert settings.concurrency.fetch == 4
    assert settings.concurrency.cpu == 1
    assert settings.concurrency.llm == 2
    assert settings.concurrency.maintenance == 1
    assert settings.concurrency.default == 2


def test_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RADAR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setenv("RADAR_MIGRATIONS_DIR", str(tmp_path / "migrations"))
    monkeypatch.setenv("RADAR_TIMEZONE", "UTC")
    monkeypatch.setenv("RADAR_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("RADAR_HTTP_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("RADAR_SCHEDULER_TICK_SECONDS", "5")
    monkeypatch.setenv("RADAR_SOURCES_NOTE", "notes/sources.md")
    monkeypatch.setenv("RADAR_SOURCES_SYNC_SECONDS", "120")
    monkeypatch.setenv("RADAR_CONCURRENCY__FETCH", "8")
    monkeypatch.setenv("RADAR_CONCURRENCY__CPU", "2")

    settings = Settings(_env_file=None)
    assert settings.data_dir == tmp_path / "data"
    assert settings.vault_root == tmp_path / "vault"
    assert settings.migrations_dir == tmp_path / "migrations"
    assert settings.timezone == "UTC"
    assert settings.log_level == "DEBUG"
    assert settings.http_timeout_seconds == 30.0
    assert settings.scheduler_tick_seconds == 5.0
    assert settings.sources_note == Path("notes/sources.md")
    assert settings.resolved_sources_note == tmp_path / "vault" / "notes/sources.md"
    assert settings.sources_sync_seconds == 120
    assert settings.concurrency.fetch == 8
    assert settings.concurrency.cpu == 2


def test_env_example_extra_keys_are_ignored_by_settings(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RADAR_TIMEZONE=UTC\nGITHUB_TOKEN=secret-token\nVAULT_HOST_PATH=/some/host/path\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    assert settings.timezone == "UTC"


def test_env_file_loading(tmp_path: Path) -> None:
    env_file = tmp_path / "custom.env"
    env_file.write_text(
        "RADAR_TIMEZONE=UTC\n"
        f"RADAR_DATA_DIR={tmp_path / 'from-file'}\n"
        "RADAR_CONCURRENCY__DEFAULT=3\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    assert settings.timezone == "UTC"
    assert settings.data_dir == tmp_path / "from-file"
    assert settings.concurrency.default == 3


@pytest.mark.parametrize(
    "overrides",
    [
        {"timezone": "Mars/Phobos"},
        {"log_level": "TRACE"},
        {"http_timeout_seconds": 0},
        {"http_connect_timeout_seconds": 100},
        {"http_max_bytes": 10},
        {"http_max_redirects": 100},
        {"http_per_host_concurrency": 0},
        {"http_global_concurrency": 65},
        {"scheduler_tick_seconds": 0},
        {"sources_sync_seconds": 59},
        {"sources_sync_seconds": 3601},
        {"job_retention_days": -1},
        {"backup_keep": 0},
        {"worker_id": ""},
        {"concurrency": {"default": 0}},
        {"concurrency": {"fetch": 1, "unknown": 1}},
    ],
)
def test_invalid_settings(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_derived_paths_and_ensure_data_dirs(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    custom_db_dir = tmp_path / "custom-db"
    backup_dir = tmp_path / "backups"
    vault = tmp_path / "vault"
    vault.mkdir()

    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        db_path=custom_db_dir / "radar.db",
        vault_root=vault,
        backup_dir=backup_dir,
        worker_id="test-worker",
        migrations_dir=tmp_path / "migrations",
    )
    assert settings.resolved_db_path == custom_db_dir / "radar.db"
    assert settings.resolved_backup_dir == backup_dir
    assert settings.resolved_sources_note == vault / "_sources.md"

    settings.ensure_data_dirs()
    for directory in (data_dir, custom_db_dir, backup_dir):
        assert directory.is_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_load_modules_file_valid(tmp_path: Path) -> None:
    path = tmp_path / "modules.yaml"
    path.write_text(
        "version: 1\nenabled: [processing, brief]\nconfig:\n  brief:\n    limit: 7\n",
        encoding="utf-8",
    )
    modules = load_modules_file(path)
    assert modules.version == 1
    assert modules.enabled == ["processing", "brief"]
    assert modules.config == {"brief": {"limit": 7}}


def test_load_modules_file_empty_is_defaults(tmp_path: Path) -> None:
    path = tmp_path / "modules.yaml"
    path.write_text("", encoding="utf-8")
    modules = load_modules_file(path)
    assert modules.enabled == []
    assert modules.config == {}


@pytest.mark.parametrize(
    "content",
    [
        "version: 1\nenabled: [Brief]\n",
        "version: 1\nenabled: [brief, brief]\n",
        "version: 2\n",
        "version: 1\nunknown: true\n",
        "- not-a-mapping\n",
        "version: [broken\n",
    ],
)
def test_load_modules_file_invalid(tmp_path: Path, content: str) -> None:
    path = tmp_path / "modules.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_modules_file(path)


def test_load_modules_file_missing(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_modules_file(tmp_path / "missing.yaml")
