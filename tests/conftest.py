from __future__ import annotations

import os
from pathlib import Path

import pytest

from radar.core.config import Settings
from radar.core.db import Database
from radar.core.migrations import apply_pending
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.repositories.schedules import SchedulesRepo

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "migrations"


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep tests independent from the developer's environment and .env file."""
    for key in list(os.environ):
        if key.upper().startswith("RADAR_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    vault = tmp_path / "vault"
    vault.mkdir()
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        vault_root=vault,
        migrations_dir=MIGRATIONS_DIR,
        worker_id="test-worker",
    )


@pytest.fixture
def database(settings: Settings) -> Database:
    settings.ensure_data_dirs()
    db = Database(settings.resolved_db_path)
    apply_pending(db, settings.migrations_dir / "core", scope="core")
    return db


@pytest.fixture
def jobs_repo(database: Database) -> JobsRepo:
    return JobsRepo(database)


@pytest.fixture
def schedules_repo(database: Database) -> SchedulesRepo:
    return SchedulesRepo(database)


@pytest.fixture
def kv_repo(database: Database) -> KvRepo:
    return KvRepo(database)
