from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from radar.app import create_app
from radar.core.constants import BACKUP_LAST_KEY
from radar.core.db import Database
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.kv import KvRepo
from radar.core.timeutil import now_utc

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    vault = tmp_path / "vault"
    vault.mkdir()
    data = tmp_path / "data"
    monkeypatch.setenv("RADAR_DATA_DIR", str(data))
    monkeypatch.setenv("RADAR_VAULT_ROOT", str(vault))
    monkeypatch.setenv("RADAR_MIGRATIONS_DIR", str(MIGRATIONS_DIR))
    monkeypatch.setenv("RADAR_SOURCES_FILE", str(tmp_path / "sources.yaml"))
    monkeypatch.setenv("RADAR_WORKER_ID", "test-worker")
    return {"data": str(data), "vault": str(vault)}


def _invoke(args: list[str]):  # type: ignore[no-untyped-def]
    return CliRunner().invoke(create_app(), args)


def _finished_job(repo: JobsRepo, *, status: str, finished_at: object, now: object) -> int:
    job_id = repo.enqueue(type="core.noop", run_after=now, now=now)  # type: ignore[arg-type]
    assert job_id is not None
    claimed = repo.claim_next(
        types=["core.noop"],
        timeouts={"core.noop": 30},
        worker_id="test-worker",
        now=now,  # type: ignore[arg-type]
    )
    assert claimed is not None
    if status == "done":
        repo.mark_done(job_id, now=finished_at)  # type: ignore[arg-type]
    elif status == "dead":
        repo.mark_dead(job_id, error="boom", now=finished_at)  # type: ignore[arg-type]
    else:
        repo.mark_cancelled(job_id, reason="stop", now=finished_at)  # type: ignore[arg-type]
    return job_id


def test_jobs_purge_cli(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    db = Database(Path(cli_env["data"]) / "radar.db")
    repo = JobsRepo(db)
    now = now_utc()

    old_done = _finished_job(repo, status="done", finished_at=now - timedelta(days=100), now=now)
    recent_done = _finished_job(repo, status="done", finished_at=now - timedelta(days=1), now=now)
    old_dead = _finished_job(repo, status="dead", finished_at=now - timedelta(days=100), now=now)
    old_cancelled = _finished_job(
        repo, status="cancelled", finished_at=now - timedelta(days=100), now=now
    )
    queued_id = repo.enqueue(type="core.noop", run_after=now + timedelta(days=10), now=now)
    assert queued_id is not None

    result = _invoke(["jobs", "purge"])
    assert result.exit_code == 0, result.output
    assert "Purged 1 done job(s) older than 90 day(s)." in result.output
    assert repo.get(old_done) is None
    assert repo.get(recent_done) is not None
    assert repo.get(old_dead) is not None
    assert repo.get(old_cancelled) is not None
    assert repo.get(queued_id) is not None

    dead_result = _invoke(["jobs", "purge", "--status", "dead", "--older-than-days", "0"])
    assert dead_result.exit_code == 0, dead_result.output
    assert "Purged 1 dead job(s) older than 0 day(s)." in dead_result.output
    assert repo.get(old_dead) is None
    assert repo.get(recent_done) is not None

    cancelled_result = _invoke(["jobs", "purge", "--status", "cancelled", "--older-than-days", "0"])
    assert cancelled_result.exit_code == 0, cancelled_result.output
    assert repo.get(old_cancelled) is None
    assert repo.get(queued_id) is not None

    listed = _invoke(["jobs", "list", "--json"])
    assert listed.exit_code == 0
    remaining = {job["id"] for job in json.loads(listed.output)}
    assert remaining == {recent_done, queued_id}

    invalid_status = _invoke(["jobs", "purge", "--status", "queued"])
    assert invalid_status.exit_code == 1
    assert "--status must be one of" in invalid_status.output

    bogus_status = _invoke(["jobs", "purge", "--status", "bogus"])
    assert bogus_status.exit_code == 1

    negative = _invoke(["jobs", "purge", "--older-than-days", "-1"])
    assert negative.exit_code == 1
    assert "non-negative" in negative.output


def test_backup_cli_creates_backup_and_updates_kv(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    result = _invoke(["backup"])
    assert result.exit_code == 0, result.output
    assert "Backup created:" in result.output
    backup_dir = Path(cli_env["data"]) / "backups"
    backups = sorted(backup_dir.glob("radar-*.db"))
    assert len(backups) == 1
    db = Database(Path(cli_env["data"]) / "radar.db")
    record = KvRepo(db).get_json(BACKUP_LAST_KEY)
    assert isinstance(record, dict)
    assert record["path"] == str(backups[0])
    assert record["size_bytes"] == backups[0].stat().st_size
    assert record["removed"] == []
