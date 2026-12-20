"""Injectable clock abstraction (tests use a fake clock in later milestones)."""

from datetime import datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from radar.core.timeutil import now_utc


class Clock(Protocol):
    """Time source: always aware UTC for now(), configured zone for scheduling/display."""

    def now(self) -> datetime: ...

    @property
    def tz(self) -> ZoneInfo: ...


class SystemClock:
    """Production clock backed by the system wall clock."""

    def __init__(self, timezone: str) -> None:
        self._tz = ZoneInfo(timezone)

    def now(self) -> datetime:
        return now_utc()

    @property
    def tz(self) -> ZoneInfo:
        return self._tz
