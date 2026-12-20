from __future__ import annotations

from datetime import UTC, datetime

from radar.core.clock import SystemClock


def test_system_clock_now_is_aware_utc() -> None:
    clock = SystemClock("Europe/Moscow")
    before = datetime.now(UTC)
    current = clock.now()
    after = datetime.now(UTC)

    assert current.tzinfo is not None
    assert current.utcoffset() is not None
    assert current.utcoffset().total_seconds() == 0
    assert before <= current <= after
    assert current.microsecond >= 0


def test_system_clock_timezone() -> None:
    clock = SystemClock("Europe/Moscow")
    assert clock.tz.key == "Europe/Moscow"
