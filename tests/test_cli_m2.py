from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from radar.app import create_app
from radar.core.contracts import ScheduleSpec
from radar.core.db import Database
from radar.core.repositories.jobs import JobsRepo
from radar.core.repositories.schedules import SchedulesRepo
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
    monkeypatch.setenv("RADAR_WORKER_ID", "test-worker")
    return {"data": str(data), "vault": str(vault)}


def _invoke(args: list[str]):  # type: ignore[no-untyped-def]
    return CliRunner().invoke(create_app(), args)


def _db(cli_env: dict[str, str]) -> Database:
    return Database(Path(cli_env["data"]) / "radar.db")


def test_jobs_enqueue_list_show_cancel_retry(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0

    enqueued = _invoke(["jobs", "enqueue", "core.noop"])
    assert enqueued.exit_code == 0, enqueued.output
    assert "Enqueued job" in enqueued.output

    listed = _invoke(["jobs", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    jobs = json.loads(listed.output)
    assert len(jobs) == 1
    job = jobs[0]
    job_id = job["id"]
    assert job["type"] == "core.noop"
    assert job["status"] == "queued"
    assert job["payload"] == {}
    assert job["priority"] == 0

    text_list = _invoke(["jobs", "list"])
    assert text_list.exit_code == 0
    assert f"{job_id}\tqueued\tcore.noop" in text_list.output

    shown = _invoke(["jobs", "show", str(job_id), "--json"])
    assert shown.exit_code == 0, shown.output
    shown_payload = json.loads(shown.output)
    assert shown_payload["id"] == job_id
    assert shown_payload["payload"] == {}

    shown_text = _invoke(["jobs", "show", str(job_id)])
    assert shown_text.exit_code == 0
    assert "type: core.noop" in shown_text.output
    assert "status: queued" in shown_text.output

    missing = _invoke(["jobs", "show", "99999"])
    assert missing.exit_code == 1

    cancelled = _invoke(["jobs", "cancel", str(job_id)])
    assert cancelled.exit_code == 0, cancelled.output
    assert f"Job {job_id} cancelled." in cancelled.output
    repo = JobsRepo(_db(cli_env))
    cancelled_job = repo.get(job_id)
    assert cancelled_job is not None and cancelled_job.status == "cancelled"

    again = _invoke(["jobs", "cancel", str(job_id)])
    assert again.exit_code == 0
    assert f"Job {job_id} cancelled." in again.output

    retried = _invoke(["jobs", "retry", str(job_id)])
    assert retried.exit_code == 0, retried.output
    assert f"Job {job_id} requeued." in retried.output
    retried_job = repo.get(job_id)
    assert retried_job is not None
    assert retried_job.status == "queued"
    assert retried_job.attempts == 0

    retry_running_like = _invoke(["jobs", "retry", str(job_id)])
    assert retry_running_like.exit_code == 1  # queued cannot be retried manually

    assert _invoke(["jobs", "cancel", "99999"]).exit_code == 1


def test_jobs_enqueue_validation_errors(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0

    assert _invoke(["jobs", "enqueue", "unknown.job"]).exit_code == 1
    assert _invoke(["jobs", "enqueue", "core.noop", "--payload", "not-json"]).exit_code == 1
    assert _invoke(["jobs", "enqueue", "core.noop", "--payload", "[]"]).exit_code == 1
    assert (
        _invoke(["jobs", "enqueue", "core.noop", "--payload", '{"unexpected": 1}']).exit_code == 1
    )
    assert _invoke(["jobs", "list", "--status", "bogus"]).exit_code == 1
    assert _invoke(["jobs", "list", "--limit", "0"]).exit_code == 1
    assert _invoke(["jobs", "list", "--limit", "1001"]).exit_code == 1


def test_jobs_cancel_running_requests_cancellation(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    repo = JobsRepo(_db(cli_env))
    now = now_utc()
    job_id = repo.enqueue(type="core.noop", run_after=now, max_attempts=1, now=now)
    assert job_id is not None
    claimed = repo.claim_next(
        types=["core.noop"],
        timeouts={"core.noop": 30},
        worker_id="test-worker",
        now=now,
    )
    assert claimed is not None

    result = _invoke(["jobs", "cancel", str(job_id), "--reason", "operator stop"])
    assert result.exit_code == 0, result.output
    assert "Cancellation requested" in result.output
    running = repo.get(job_id)
    assert running is not None
    assert running.status == "running"
    assert running.cancel_reason == "operator stop"
    assert repo.cancel_requests("test-worker") == {job_id: "operator stop"}


def test_schedule_list_toggle_and_run_now(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    db = _db(cli_env)
    now = now_utc()
    spec = ScheduleSpec(
        id="test.sched",
        job_type="core.noop",
        kind="interval",
        interval_seconds=3600,
        timezone="UTC",
        payload={},
    )
    SchedulesRepo(db).insert(spec=spec, owner="core", next_run_at=now, now=now)

    listed = _invoke(["schedule", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    schedules = json.loads(listed.output)
    assert [item["id"] for item in schedules] == ["test.sched"]
    assert schedules[0]["job_type"] == "core.noop"
    assert schedules[0]["enabled"] is True

    text = _invoke(["schedule", "list"])
    assert text.exit_code == 0
    assert "test.sched\tenabled\tcore.noop" in text.output

    disabled = _invoke(["schedule", "disable", "test.sched"])
    assert disabled.exit_code == 0, disabled.output
    row = SchedulesRepo(db).get("test.sched")
    assert row is not None and row.enabled is False
    assert _invoke(["schedule", "enable", "test.sched"]).exit_code == 0
    row = SchedulesRepo(db).get("test.sched")
    assert row is not None and row.enabled is True

    run_now = _invoke(["schedule", "run-now", "test.sched"])
    assert run_now.exit_code == 0, run_now.output
    assert "Enqueued job" in run_now.output
    jobs = JobsRepo(db).list()
    assert len(jobs) == 1
    assert jobs[0].type == "core.noop"
    assert jobs[0].status == "queued"
    assert jobs[0].idempotency_key is not None
    assert jobs[0].idempotency_key.startswith("sched:test.sched:manual:")

    assert _invoke(["schedule", "run-now", "missing.sched"]).exit_code == 1
    assert _invoke(["schedule", "disable", "missing.sched"]).exit_code == 1
    assert _invoke(["schedule", "enable", "missing.sched"]).exit_code == 1


def test_schedule_run_now_rejects_unregistered_job_type(cli_env: dict[str, str]) -> None:
    assert _invoke(["db", "upgrade"]).exit_code == 0
    db = _db(cli_env)
    now = now_utc()
    spec = ScheduleSpec(
        id="test.unknown",
        job_type="unknown.job",
        kind="interval",
        interval_seconds=3600,
        timezone="UTC",
    )
    SchedulesRepo(db).insert(spec=spec, owner="core", next_run_at=now, now=now)
    result = _invoke(["schedule", "run-now", "test.unknown"])
    assert result.exit_code == 1
    assert "unregistered job type" in result.output
    assert JobsRepo(db).list() == []
