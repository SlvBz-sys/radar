from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from radar.core.errors import DatabaseError
from radar.core.repositories.jobs import JobsRepo
from radar.core.timeutil import format_utc

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)
TIMEOUTS = {"test.job": 30, "other.job": 10}


def test_enqueue_and_idempotency(jobs_repo: JobsRepo) -> None:
    first = jobs_repo.enqueue(
        type="test.job",
        payload={"b": 1, "a": 2},
        run_after=T0,
        max_attempts=3,
        idempotency_key="key-1",
        now=T0,
    )
    assert first is not None
    duplicate = jobs_repo.enqueue(
        type="test.job",
        payload={"b": 1, "a": 2},
        run_after=T0,
        max_attempts=3,
        idempotency_key="key-1",
        now=T0,
    )
    assert duplicate is None

    second = jobs_repo.enqueue(
        type="other.job",
        payload={},
        run_after=T0,
        max_attempts=1,
        idempotency_key=None,
        now=T0,
    )
    third = jobs_repo.enqueue(
        type="other.job",
        payload={},
        run_after=T0,
        max_attempts=1,
        idempotency_key=None,
        now=T0,
    )
    assert second is not None and third is not None

    job = jobs_repo.get(first)
    assert job is not None
    assert job.type == "test.job"
    assert job.status == "queued"
    assert job.attempts == 0
    assert job.max_attempts == 3
    assert job.payload() == {"a": 2, "b": 1}
    assert job.payload_json == '{"a":2,"b":1}'
    assert job.created_at == T0
    assert job.run_after == T0
    assert job.idempotency_key == "key-1"
    assert jobs_repo.get(99999) is None
    assert len(jobs_repo.list()) == 3


def test_claim_next_respects_priority_time_and_types(jobs_repo: JobsRepo) -> None:
    low = jobs_repo.enqueue(type="test.job", priority=0, run_after=T0, now=T0)
    high = jobs_repo.enqueue(type="test.job", priority=10, run_after=T0, now=T0)
    future = jobs_repo.enqueue(
        type="test.job", priority=100, run_after=T0 + timedelta(minutes=5), now=T0
    )
    other = jobs_repo.enqueue(type="other.job", priority=50, run_after=T0, now=T0)
    assert low is not None and high is not None and future is not None and other is not None

    claimed = jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    assert claimed is not None
    assert claimed.id == high
    assert claimed.status == "running"
    assert claimed.attempts == 1
    assert claimed.locked_by == "w1"
    assert claimed.locked_at == T0
    assert claimed.lease_until == T0 + timedelta(seconds=30)
    assert claimed.started_at == T0

    claimed_low = jobs_repo.claim_next(
        types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0
    )
    assert claimed_low is not None
    assert claimed_low.id == low
    assert (
        jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0) is None
    )

    future_claim = jobs_repo.claim_next(
        types=["test.job"],
        timeouts=TIMEOUTS,
        worker_id="w1",
        now=T0 + timedelta(minutes=5),
    )
    assert future_claim is not None
    assert future_claim.id == future

    other_claim = jobs_repo.claim_next(
        types=["other.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0
    )
    assert other_claim is not None
    assert other_claim.id == other
    assert other_claim.lease_until == T0 + timedelta(seconds=10)

    assert jobs_repo.claim_next(types=[], timeouts=TIMEOUTS, worker_id="w1", now=T0) is None


def test_claim_missing_timeout_rolls_back(jobs_repo: JobsRepo) -> None:
    job_id = jobs_repo.enqueue(type="test.job", run_after=T0, now=T0)
    assert job_id is not None
    with pytest.raises(DatabaseError, match="Missing timeout_seconds"):
        jobs_repo.claim_next(types=["test.job"], timeouts={}, worker_id="w1", now=T0)
    job = jobs_repo.get(job_id)
    assert job is not None
    assert job.status == "queued"
    assert job.attempts == 0


def test_retry_dead_done_and_error_truncation(jobs_repo: JobsRepo) -> None:
    job_id = jobs_repo.enqueue(type="test.job", run_after=T0, max_attempts=3, now=T0)
    assert job_id is not None
    claimed = jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    assert claimed is not None
    jobs_repo.set_progress(job_id, percent=10, message="working", now=T0)

    jobs_repo.retry(job_id, run_after=T0 + timedelta(seconds=30), error="boom", now=T0)
    failed = jobs_repo.get(job_id)
    assert failed is not None
    assert failed.status == "queued"
    assert failed.attempts == 1
    assert failed.run_after == T0 + timedelta(seconds=30)
    assert failed.last_error == "boom"
    assert failed.locked_by is None and failed.locked_at is None and failed.lease_until is None
    assert failed.progress is None

    retried = jobs_repo.claim_next(
        types=["test.job"],
        timeouts=TIMEOUTS,
        worker_id="w1",
        now=T0 + timedelta(seconds=30),
    )
    assert retried is not None
    assert retried.attempts == 2
    jobs_repo.mark_done(job_id, now=T0 + timedelta(seconds=31))
    done = jobs_repo.get(job_id)
    assert done is not None
    assert done.status == "done"
    assert done.finished_at == T0 + timedelta(seconds=31)
    assert done.last_error is None
    assert done.locked_by is None

    dead_id = jobs_repo.enqueue(type="test.job", run_after=T0, now=T0)
    assert dead_id is not None
    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    jobs_repo.mark_dead(dead_id, error="x" * 700, now=T0)
    dead = jobs_repo.get(dead_id)
    assert dead is not None
    assert dead.status == "dead"
    assert dead.last_error is not None
    assert len(dead.last_error) == 500
    assert dead.finished_at == T0


def test_cancel_queued_running_and_manual_retry(jobs_repo: JobsRepo) -> None:
    queued_id = jobs_repo.enqueue(type="test.job", run_after=T0, now=T0)
    assert queued_id is not None
    cancelled = jobs_repo.cancel(queued_id, reason="not needed", now=T0)
    assert cancelled is not None
    assert cancelled.status == "cancelled"
    assert cancelled.cancel_reason == "not needed"
    assert cancelled.finished_at == T0
    assert jobs_repo.cancel(99999, reason="x", now=T0) is None

    running_id = jobs_repo.enqueue(type="test.job", run_after=T0, now=T0)
    assert running_id is not None
    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    requested = jobs_repo.cancel(running_id, reason="stop it", now=T0)
    assert requested is not None
    assert requested.status == "running"
    assert requested.cancel_requested_at == T0
    assert requested.cancel_reason == "stop it"
    assert jobs_repo.cancel_requests("w1") == {running_id: "stop it"}
    assert jobs_repo.cancel_requests("w2") == {}

    jobs_repo.set_progress(running_id, percent=50, message="step", now=T0)
    jobs_repo.mark_cancelled(running_id, reason="stop it", now=T0 + timedelta(seconds=1))
    final = jobs_repo.get(running_id)
    assert final is not None
    assert final.status == "cancelled"
    assert final.finished_at == T0 + timedelta(seconds=1)
    assert final.progress is None
    assert final.locked_by is None

    assert jobs_repo.manual_retry(running_id, now=T0 + timedelta(seconds=2))
    requeued = jobs_repo.get(running_id)
    assert requeued is not None
    assert requeued.status == "queued"
    assert requeued.attempts == 0
    assert requeued.run_after == T0 + timedelta(seconds=2)
    assert requeued.cancel_requested_at is None
    assert requeued.cancel_reason is None
    assert requeued.started_at is None
    assert requeued.finished_at is None
    assert not jobs_repo.manual_retry(running_id, now=T0 + timedelta(seconds=3))
    assert not jobs_repo.manual_retry(99999, now=T0)


def test_progress_validation_and_truncation(jobs_repo: JobsRepo) -> None:
    job_id = jobs_repo.enqueue(type="test.job", run_after=T0, now=T0)
    assert job_id is not None
    jobs_repo.set_progress(job_id, percent=99, message="before claim", now=T0)
    assert (job := jobs_repo.get(job_id)) is not None
    assert job.progress is None  # only running jobs accept progress

    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    jobs_repo.set_progress(job_id, percent=40, message="x" * 700, now=T0)
    running = jobs_repo.get(job_id)
    assert running is not None and running.progress is not None
    assert running.progress["percent"] == 40
    assert running.progress["updated_at"] == format_utc(T0)
    assert isinstance(running.progress["message"], str)
    assert len(running.progress["message"]) == 500

    with pytest.raises(ValueError, match="between 0 and 100"):
        jobs_repo.set_progress(job_id, percent=101, now=T0)
    with pytest.raises(ValueError, match="between 0 and 100"):
        jobs_repo.set_progress(job_id, percent=-1, now=T0)

    jobs_repo.set_progress(job_id, percent=None, message=None, now=T0)
    cleared = jobs_repo.get(job_id)
    assert cleared is not None and cleared.progress is not None
    assert cleared.progress["percent"] is None
    assert cleared.progress["message"] is None


def test_recover_worker_jobs(jobs_repo: JobsRepo) -> None:
    normal = jobs_repo.enqueue(type="test.job", run_after=T0, max_attempts=3, now=T0)
    final = jobs_repo.enqueue(type="test.job", run_after=T0, max_attempts=1, now=T0)
    foreign = jobs_repo.enqueue(type="test.job", run_after=T0, max_attempts=3, now=T0)
    assert normal is not None and final is not None and foreign is not None

    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w2", now=T0)

    later = T0 + timedelta(seconds=5)
    assert jobs_repo.recover_worker_jobs("w1", now=later) == 2

    recovered_normal = jobs_repo.get(normal)
    assert recovered_normal is not None
    assert recovered_normal.status == "queued"
    assert recovered_normal.attempts == 1
    assert recovered_normal.run_after == later
    assert recovered_normal.locked_by is None

    recovered_final = jobs_repo.get(final)
    assert recovered_final is not None
    assert recovered_final.status == "dead"
    assert recovered_final.last_error == "worker restarted after final attempt"
    assert recovered_final.finished_at == later

    still_foreign = jobs_repo.get(foreign)
    assert still_foreign is not None
    assert still_foreign.status == "running"
    assert still_foreign.locked_by == "w2"

    assert jobs_repo.recover_worker_jobs("w1", now=later) == 0


def test_reap_expired_leases(jobs_repo: JobsRepo) -> None:
    normal = jobs_repo.enqueue(type="test.job", run_after=T0, max_attempts=3, now=T0)
    final = jobs_repo.enqueue(type="test.job", run_after=T0, max_attempts=1, now=T0)
    assert normal is not None and final is not None
    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)

    assert jobs_repo.reap_expired(now=T0 + timedelta(seconds=29)) == 0
    expiry = T0 + timedelta(seconds=30)
    assert jobs_repo.reap_expired(now=expiry) == 2

    reaped = jobs_repo.get(normal)
    assert reaped is not None
    assert reaped.status == "queued"
    assert reaped.attempts == 1
    assert reaped.run_after == expiry
    assert reaped.last_error == "lease expired"
    assert reaped.locked_by is None

    reaped_final = jobs_repo.get(final)
    assert reaped_final is not None
    assert reaped_final.status == "dead"
    assert reaped_final.last_error == "lease expired after final attempt"
    assert reaped_final.finished_at == expiry

    assert jobs_repo.reap_expired(now=expiry) == 0


def test_requeue_interrupted_refunds_attempt(jobs_repo: JobsRepo) -> None:
    job_id = jobs_repo.enqueue(type="test.job", run_after=T0, max_attempts=1, now=T0)
    assert job_id is not None
    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    later = T0 + timedelta(seconds=3)
    jobs_repo.requeue_interrupted(job_id, now=later)
    job = jobs_repo.get(job_id)
    assert job is not None
    assert job.status == "queued"
    assert job.attempts == 0
    assert job.run_after == later
    assert job.locked_by is None
    assert job.lease_until is None
    assert job.started_at == T0  # first start is kept as history


def test_list_filters_and_summary(jobs_repo: JobsRepo) -> None:
    done = jobs_repo.enqueue(type="test.job", run_after=T0, now=T0)
    dead = jobs_repo.enqueue(type="test.job", run_after=T0, now=T0)
    queued = jobs_repo.enqueue(type="other.job", run_after=T0, now=T0)
    assert done is not None and dead is not None and queued is not None

    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    jobs_repo.mark_done(done, now=T0)
    assert jobs_repo.claim_next(types=["test.job"], timeouts=TIMEOUTS, worker_id="w1", now=T0)
    jobs_repo.mark_dead(dead, error="bad", now=T0 + timedelta(hours=1))

    summary = jobs_repo.summary(now=T0 + timedelta(hours=2))
    assert summary.queued == 1
    assert summary.running == 0
    assert summary.expired_leases == 0
    assert summary.dead_24h == 1

    assert [job.id for job in jobs_repo.list(status="queued")] == [queued]
    assert [job.id for job in jobs_repo.list(type_name="test.job")] == [dead, done]
    assert len(jobs_repo.list(limit=1)) == 1
