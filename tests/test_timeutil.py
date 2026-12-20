from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from radar.core.timeutil import format_utc, localize, now_utc, parse_utc


def test_format_and_parse_roundtrip() -> None:
    value = datetime(2026, 12, 20, 7, 0, 1, 123456, tzinfo=UTC)
    text = format_utc(value)
    assert text == "2026-12-20T07:00:01.123456Z"
    assert parse_utc(text) == value


def test_format_converts_offset_to_utc() -> None:
    msk = timezone(timedelta(hours=3))
    value = datetime(2026, 12, 20, 10, 0, 0, 0, tzinfo=msk)
    assert format_utc(value) == "2026-12-20T07:00:00.000000Z"


def test_format_rejects_naive() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        format_utc(datetime(2026, 12, 20, 7, 0, 0))


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "2026-12-20T07:00:00Z",
        "2026-12-20 07:00:00.000000Z",
        "2026-13-20T07:00:00.000000Z",
        "not-a-date",
    ],
)
def test_parse_rejects_bad_format(bad: str) -> None:
    with pytest.raises(ValueError, match="Invalid UTC timestamp"):
        parse_utc(bad)


def test_lexicographic_order_matches_chronology() -> None:
    first = format_utc(datetime(2026, 12, 20, 6, 59, 59, 999999, tzinfo=UTC))
    second = format_utc(datetime(2026, 12, 20, 7, 0, 0, 0, tzinfo=UTC))
    assert first < second


def test_localize() -> None:
    value = datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)
    localized = localize(value, ZoneInfo("Europe/Moscow"))
    assert localized.hour == 10
    assert localized.tzinfo is not None
    assert localized.utcoffset() == timedelta(hours=3)


def test_localize_rejects_naive() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        localize(datetime(2026, 12, 20, 7, 0, 0), ZoneInfo("UTC"))


def test_now_utc_is_aware_utc() -> None:
    current = now_utc()
    assert current.tzinfo is UTC
    assert current.utcoffset() == timedelta(0)
