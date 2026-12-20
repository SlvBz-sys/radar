from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from radar.core.contracts import HttpResponse


class StubHttpClient:
    """HttpClient stub for M2 worker tests: any network attempt is a test bug."""

    async def get(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        del etag, last_modified, headers
        raise AssertionError(f"Unexpected HTTP request in unit test: {url}")

    async def aclose(self) -> None:
        return None


class FakeClock:
    """Controllable aware-UTC clock for deterministic scheduler/worker tests."""

    def __init__(
        self,
        start: datetime | None = None,
        timezone: str = "Europe/Moscow",
    ) -> None:
        self._now = start if start is not None else datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)
        self._tz = ZoneInfo(timezone)

    def now(self) -> datetime:
        return self._now

    @property
    def tz(self) -> ZoneInfo:
        return self._tz

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)

    def set(self, moment: datetime) -> None:
        self._now = moment


async def wait_until(predicate: Callable[[], object], *, timeout: float = 3.0) -> None:
    """Poll a synchronous predicate until it is truthy or fail after timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if predicate():
            return
        if loop.time() >= deadline:
            raise AssertionError("condition was not met in time")
        await asyncio.sleep(0.01)
