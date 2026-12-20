from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from croniter import croniter
from pydantic import BaseModel

from radar.core.contracts import HandlerSpec, ScheduleSpec
from radar.core.jitter import deterministic_jitter
from radar.core.scheduler.cron import (
    initial_next_run,
    next_cron,
    next_interval_after,
    validate_cron,
)

T0 = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)


class EmptyPayload(BaseModel):
    pass


async def _noop(ctx: object, payload: object) -> None:
    del ctx, payload


def test_next_cron_moscow_local_time() -> None:
    # 03:00 UTC == 06:00 MSK; next 07:00 MSK == 04:00 UTC.
    after = datetime(2026, 12, 20, 3, 0, 0, tzinfo=UTC)
    assert next_cron("0 7 * * *", "Europe/Moscow", after) == datetime(
        2026, 12, 20, 4, 0, 0, tzinfo=UTC
    )
    # Exactly at the occurrence (04:00 UTC == 07:00 MSK) -> strictly next day.
    exact = datetime(2026, 12, 20, 4, 0, 0, tzinfo=UTC)
    assert next_cron("0 7 * * *", "Europe/Moscow", exact) == exact + timedelta(days=1)


def test_next_cron_invalid_and_naive() -> None:
    with pytest.raises(ValueError, match="Invalid cron"):
        next_cron("not a cron", "UTC", T0)
    with pytest.raises(ValueError, match="timezone-aware"):
        next_cron("0 7 * * *", "UTC", datetime(2026, 12, 20, 7, 0))


def test_validate_cron() -> None:
    validate_cron("*/5 * * * *")
    with pytest.raises(ValueError, match="Invalid cron"):
        validate_cron("61 * * * *")


def test_next_interval_after_keeps_cadence() -> None:
    slot = T0
    assert next_interval_after(1800, slot, T0) == slot + timedelta(seconds=1800)
    assert next_interval_after(1800, slot, T0 + timedelta(minutes=10)) == slot + timedelta(
        seconds=1800
    )
    assert next_interval_after(1800, slot, slot + timedelta(seconds=1800)) == slot + timedelta(
        seconds=3600
    )
    assert next_interval_after(1800, slot, slot + timedelta(minutes=125)) == slot + timedelta(
        minutes=150
    )
    assert next_interval_after(1800, slot, slot - timedelta(minutes=1)) == slot
    with pytest.raises(ValueError, match="positive"):
        next_interval_after(0, slot, slot)


def test_initial_next_run_interval_uses_deterministic_jitter() -> None:
    spec = ScheduleSpec(
        id="daily.work",
        job_type="test.job",
        kind="interval",
        interval_seconds=1800,
        timezone="UTC",
    )
    expected_offset = deterministic_jitter("daily.work", 180)
    assert initial_next_run(spec, T0) == T0 + timedelta(seconds=expected_offset)
    assert deterministic_jitter("daily.work", 180) == expected_offset
    assert deterministic_jitter("k", 0) == 0


def test_initial_next_run_cron() -> None:
    spec = ScheduleSpec(
        id="daily.cron",
        job_type="test.job",
        kind="cron",
        cron="0 7 * * *",
        timezone="Europe/Moscow",
    )
    expected = next_cron("0 7 * * *", "Europe/Moscow", T0)
    assert initial_next_run(spec, T0) == expected
    assert croniter.is_valid("0 7 * * *")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"id": "Bad Id", "job_type": "test.job", "kind": "cron", "cron": "0 7 * * *"},
        {"id": "ok.id", "job_type": "Bad Type", "kind": "cron", "cron": "0 7 * * *"},
        {"id": "ok.id", "job_type": "test.job", "kind": "interval"},
        {"id": "ok.id", "job_type": "test.job", "kind": "interval", "interval_seconds": 59},
        {
            "id": "ok.id",
            "job_type": "test.job",
            "kind": "interval",
            "interval_seconds": 60,
            "cron": "0 7 * * *",
        },
        {"id": "ok.id", "job_type": "test.job", "kind": "cron"},
        {"id": "ok.id", "job_type": "test.job", "kind": "cron", "cron": "bad cron"},
        {
            "id": "ok.id",
            "job_type": "test.job",
            "kind": "cron",
            "cron": "0 7 * * *",
            "interval_seconds": 60,
        },
        {
            "id": "ok.id",
            "job_type": "test.job",
            "kind": "cron",
            "cron": "0 7 * * *",
            "timezone": "Mars/X",
        },
        {
            "id": "ok.id",
            "job_type": "test.job",
            "kind": "cron",
            "cron": "0 7 * * *",
            "grace_seconds": -1,
        },
        {
            "id": "ok.id",
            "job_type": "test.job",
            "kind": "cron",
            "cron": "0 7 * * *",
            "payload": {"x": object()},
        },
    ],
)
def test_schedule_spec_validation(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        ScheduleSpec(**kwargs)  # type: ignore[arg-type]


def test_schedule_spec_copies_payload() -> None:
    payload = {"limit": 5}
    spec = ScheduleSpec(
        id="sched.test",
        job_type="test.job",
        kind="cron",
        cron="0 * * * *",
        payload=payload,
    )
    payload["limit"] = 99
    assert spec.payload == {"limit": 5}


def test_handler_spec_validation() -> None:
    with pytest.raises(ValueError, match="Invalid handler type"):
        HandlerSpec(type="Bad Type", payload_model=EmptyPayload, run=_noop)
    with pytest.raises(ValueError, match="BaseModel"):
        HandlerSpec(type="test.job", payload_model=dict, run=_noop)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="concurrency group"):
        HandlerSpec(type="test.job", payload_model=EmptyPayload, run=_noop, concurrency_group="Bad")
    with pytest.raises(ValueError, match="timeout_seconds"):
        HandlerSpec(type="test.job", payload_model=EmptyPayload, run=_noop, timeout_seconds=0)
    with pytest.raises(ValueError, match="max_attempts"):
        HandlerSpec(type="test.job", payload_model=EmptyPayload, run=_noop, max_attempts=0)
    with pytest.raises(ValueError, match="backoff"):
        HandlerSpec(
            type="test.job",
            payload_model=EmptyPayload,
            run=_noop,
            backoff_base_seconds=-1,
        )
    spec = HandlerSpec(type="test.job", payload_model=EmptyPayload, run=_noop)
    assert spec.concurrency_group == "default"
    assert spec.timeout_seconds == 300
