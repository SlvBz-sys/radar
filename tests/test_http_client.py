from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from radar.core.collect.http import AsyncHttpClient
from radar.core.config import Settings
from radar.core.errors import PermanentJobError, RetryableJobError, RetryLaterJobError


async def _fake_sleep(delays: list[float], delay: float) -> None:
    delays.append(delay)


def _client(
    settings: Settings,
    handler: Callable[[httpx.Request], Any],
    sleeps: list[float] | None = None,
    *,
    retry_attempts: int = 3,
    retry_backoff_seconds: float = 0.5,
    max_bytes: int | None = None,
) -> AsyncHttpClient:
    cfg = settings
    if max_bytes is not None:
        cfg = settings.model_copy(update={"http_max_bytes": max_bytes})
    sleep_cb = None
    if sleeps is not None:

        async def _sleep(delay: float) -> None:
            await _fake_sleep(sleeps, delay)

        sleep_cb = _sleep
    return AsyncHttpClient(
        cfg,
        transport=httpx.MockTransport(handler),
        sleep=sleep_cb,
        retry_attempts=retry_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
    )


async def test_get_success_headers_and_conditional_get(settings: Settings) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update({key.lower(): value for key, value in request.headers.items()})
        return httpx.Response(
            200,
            content=b"hello",
            headers={"ETag": "e1", "Last-Modified": "Wed, 01 Jan 2026 00:00:00 GMT"},
        )

    client = _client(settings, handler)
    try:
        response = await client.get(
            "https://example.com/feed",
            etag="old-etag",
            last_modified="Wed, 01 Jan 2025 00:00:00 GMT",
            headers={"Accept": "application/xml", "X-Test": "1"},
        )
    finally:
        await client.aclose()

    assert response.status == 200
    assert response.content == b"hello"
    assert response.headers["etag"] == "e1"
    assert response.headers["last-modified"] == "Wed, 01 Jan 2026 00:00:00 GMT"
    assert response.final_url == "https://example.com/feed"
    assert seen["if-none-match"] == "old-etag"
    assert seen["if-modified-since"] == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert seen["accept"] == "application/xml"
    assert seen["x-test"] == "1"
    assert seen["user-agent"].startswith("Radar/")


async def test_get_returns_304(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(304)

    client = _client(settings, handler)
    try:
        response = await client.get("https://example.com/feed", etag="e1")
    finally:
        await client.aclose()
    assert response.status == 304
    assert response.content == b""


@pytest.mark.parametrize("status", [404, 410])
async def test_permanent_http_errors(settings: Settings, status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(status)

    client = _client(settings, handler)
    try:
        with pytest.raises(PermanentJobError, match=f"HTTP {status}"):
            await client.get("https://example.com/feed")
    finally:
        await client.aclose()


async def test_5xx_is_retried_with_backoff_then_succeeds(settings: Settings) -> None:
    sleeps: list[float] = []
    responses = [httpx.Response(500), httpx.Response(503), httpx.Response(200, content=b"ok")]

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return responses.pop(0)

    client = _client(settings, handler, sleeps, retry_backoff_seconds=0.5)
    try:
        response = await client.get("https://example.com/feed")
    finally:
        await client.aclose()

    assert response.status == 200
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] < 0.7
    assert 1.0 <= sleeps[1] < 1.4


async def test_5xx_exhausted_raises_retryable(settings: Settings) -> None:
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(502)

    client = _client(settings, handler, sleeps, retry_attempts=3)
    try:
        with pytest.raises(RetryableJobError, match="HTTP 502"):
            await client.get("https://example.com/feed")
    finally:
        await client.aclose()
    assert len(sleeps) == 2  # sleeps only between attempts


async def test_503_retry_after_is_honoured(settings: Settings) -> None:
    sleeps: list[float] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        if calls == 1:
            return httpx.Response(503, headers={"Retry-After": "2"})
        return httpx.Response(200, content=b"ok")

    client = _client(settings, handler, sleeps, retry_attempts=2)
    try:
        response = await client.get("https://example.com/feed")
    finally:
        await client.aclose()
    assert response.status == 200
    assert sleeps == [2.0]


@pytest.mark.parametrize(
    ("status", "headers", "expected_delay"),
    [
        (429, {"Retry-After": "7"}, 7.0),
        (403, {"Retry-After": "120"}, 120.0),
        (401, {}, 3600.0),
        (403, {}, 3600.0),
        (429, {}, 60.0),
    ],
)
async def test_auth_and_rate_limit_raise_retry_later(
    settings: Settings,
    status: int,
    headers: dict[str, str],
    expected_delay: float,
) -> None:
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(status, headers=headers)

    client = _client(settings, handler, sleeps)
    try:
        with pytest.raises(RetryLaterJobError) as exc_info:
            await client.get("https://example.com/feed")
    finally:
        await client.aclose()
    assert exc_info.value.delay_seconds == expected_delay
    assert sleeps == []


async def test_rate_limit_reset_header(settings: Settings) -> None:
    reset_at = int(time.time()) + 120

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            403,
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset_at),
            },
        )

    client = _client(settings, handler)
    try:
        with pytest.raises(RetryLaterJobError) as exc_info:
            await client.get("https://api.github.com/repos/a/b/releases")
    finally:
        await client.aclose()
    assert 90.0 <= exc_info.value.delay_seconds <= 121.0


async def test_other_4xx_is_permanent(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(418)

    client = _client(settings, handler)
    try:
        with pytest.raises(PermanentJobError, match="HTTP 418"):
            await client.get("https://example.com/feed")
    finally:
        await client.aclose()


async def test_network_error_retried_then_retryable(settings: Settings) -> None:
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = _client(settings, handler, sleeps, retry_attempts=2, retry_backoff_seconds=0.1)
    try:
        with pytest.raises(RetryableJobError, match="HTTP error fetching"):
            await client.get("https://example.com/feed")
    finally:
        await client.aclose()
    assert len(sleeps) == 1
    assert sleeps[0] >= 0.1


async def test_response_too_large_is_permanent(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=b"x" * 20)

    client = _client(settings, handler, retry_attempts=1, max_bytes=10)
    try:
        with pytest.raises(PermanentJobError, match="exceeds 10 bytes"):
            await client.get("https://example.com/feed")
    finally:
        await client.aclose()


async def test_invalid_scheme_is_permanent_before_network(settings: Settings) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        return httpx.Response(200, content=b"")

    client = _client(settings, handler)
    try:
        with pytest.raises(PermanentJobError, match="Unsupported URL"):
            await client.get("ftp://example.com/feed")
    finally:
        await client.aclose()
    assert calls == 0


async def test_per_host_concurrency_limit(settings: Settings) -> None:
    cfg = settings.model_copy(update={"http_per_host_concurrency": 1, "http_global_concurrency": 4})
    active = 0
    max_active = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        del request
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return httpx.Response(200, content=b"ok")

    client = AsyncHttpClient(cfg, transport=httpx.MockTransport(handler))
    try:
        responses = await asyncio.gather(
            client.get("https://example.com/a"),
            client.get("https://example.com/b"),
            client.get("https://example.com/c"),
        )
    finally:
        await client.aclose()
    assert max_active == 1
    assert all(response.status == 200 for response in responses)


async def test_aclose_is_idempotent(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=b"ok")

    client = _client(settings, handler)
    await client.aclose()
    await client.aclose()
    response = await client.get("https://example.com/feed")
    assert response.status == 200
    await client.aclose()
