"""Shared async HTTP client: limits, conditional GET headers, error mapping, retries."""

from __future__ import annotations

import asyncio
import email.utils
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from radar import __version__
from radar.core.config import Settings
from radar.core.contracts import HttpResponse
from radar.core.errors import PermanentJobError, RetryableJobError, RetryLaterJobError
from radar.core.jitter import deterministic_jitter

DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 0.5
RATE_LIMIT_FALLBACK_DELAY_SECONDS = 60.0
AUTH_FALLBACK_DELAY_SECONDS = 3600.0
MAX_INLINE_RETRY_DELAY_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class _RawResponse:
    status: int
    headers: Mapping[str, str]
    content: bytes
    final_url: str


@dataclass(frozen=True, slots=True)
class HttpResponseImpl:
    status: int
    headers: Mapping[str, str]
    content: bytes
    final_url: str


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except TypeError, ValueError, OverflowError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return max(0.0, (parsed - datetime.now(UTC)).total_seconds())


def _rate_limit_reset_delay(headers: Mapping[str, str]) -> float | None:
    raw = headers.get("x-ratelimit-reset")
    if raw is None:
        return None
    try:
        reset_at = float(raw)
    except ValueError:
        return None
    return max(0.0, reset_at - datetime.now(UTC).timestamp())


class AsyncHttpClient:
    """HttpClient implementation backed by httpx.AsyncClient.

    A single instance is shared by all jobs in the process so that the per-host and global
    concurrency limits are actually global. It is lazy: no connection pool is created until
    the first request and aclose() is safe to call at any time.
    """

    def __init__(
        self,
        config: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        retry_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    ) -> None:
        self._config = config
        self._transport = transport
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._retry_attempts = max(1, retry_attempts)
        self._retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self._client: httpx.AsyncClient | None = None
        self._global_semaphore = asyncio.Semaphore(config.http_global_concurrency)
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            timeout = httpx.Timeout(
                self._config.http_timeout_seconds,
                connect=self._config.http_connect_timeout_seconds,
            )
            self._client = httpx.AsyncClient(
                headers={
                    "User-Agent": f"Radar/{__version__} (+personal RSS reader)",
                    "Accept-Encoding": "gzip",
                },
                timeout=timeout,
                follow_redirects=True,
                max_redirects=self._config.http_max_redirects,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _host_semaphore(self, netloc: str) -> asyncio.Semaphore:
        semaphore = self._host_semaphores.get(netloc)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self._config.http_per_host_concurrency)
            self._host_semaphores[netloc] = semaphore
        return semaphore

    async def _send(self, url: str, headers: Mapping[str, str]) -> _RawResponse:
        client = self._get_client()
        netloc = urlsplit(url).netloc or "unknown"
        async with (
            self._global_semaphore,
            self._host_semaphore(netloc),
            client.stream("GET", url, headers=headers) as response,
        ):
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > self._config.http_max_bytes:
                    raise PermanentJobError(
                        f"Response from {url} exceeds {self._config.http_max_bytes} bytes"
                    )
            response_headers = {key.lower(): value for key, value in response.headers.items()}
            return _RawResponse(
                status=response.status_code,
                headers=response_headers,
                content=bytes(chunks),
                final_url=str(response.url),
            )

    def _backoff(self, attempt: int, url: str) -> float:
        base = self._retry_backoff_seconds * float(2 ** (attempt - 1))
        jitter = deterministic_jitter(f"http:{url}:{attempt}", int(base * 0.2))
        return base + float(jitter)

    async def get(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise PermanentJobError(f"Unsupported URL: {url!r}")

        request_headers: dict[str, str] = dict(headers or {})
        if etag is not None:
            request_headers["If-None-Match"] = etag
        if last_modified is not None:
            request_headers["If-Modified-Since"] = last_modified

        last_error = f"failed to fetch {url}"
        for attempt in range(1, self._retry_attempts + 1):
            try:
                raw = await self._send(url, request_headers)
            except PermanentJobError:
                raise
            except httpx.TooManyRedirects as exc:
                raise PermanentJobError(f"Too many redirects for {url}: {exc}") from exc
            except httpx.TimeoutException as exc:
                last_error = f"timeout fetching {url}: {exc}"
                if attempt < self._retry_attempts:
                    await self._sleep(self._backoff(attempt, url))
                    continue
                raise RetryableJobError(last_error) from exc
            except httpx.HTTPError as exc:
                last_error = f"HTTP error fetching {url}: {exc}"
                if attempt < self._retry_attempts:
                    await self._sleep(self._backoff(attempt, url))
                    continue
                raise RetryableJobError(last_error) from exc

            status = raw.status
            if status in (200, 304):
                return HttpResponseImpl(
                    status=status,
                    headers=raw.headers,
                    content=raw.content,
                    final_url=raw.final_url,
                )
            if status in (404, 410):
                raise PermanentJobError(f"HTTP {status} for {url}")
            if status in (401, 403, 429):
                retry_after = _parse_retry_after(raw.headers.get("retry-after"))
                reset_delay = _rate_limit_reset_delay(raw.headers)
                delay = retry_after if retry_after is not None else reset_delay
                if delay is None:
                    delay = (
                        RATE_LIMIT_FALLBACK_DELAY_SECONDS
                        if status == 429
                        else AUTH_FALLBACK_DELAY_SECONDS
                    )
                raise RetryLaterJobError(delay, f"HTTP {status} for {url}")
            if status == 408 or 500 <= status <= 599:
                last_error = f"HTTP {status} for {url}"
                if attempt < self._retry_attempts:
                    retry_after = _parse_retry_after(raw.headers.get("retry-after"))
                    if retry_after is not None and retry_after <= MAX_INLINE_RETRY_DELAY_SECONDS:
                        delay = retry_after
                    else:
                        delay = self._backoff(attempt, url)
                    await self._sleep(delay)
                    continue
                raise RetryableJobError(last_error)
            raise PermanentJobError(f"HTTP {status} for {url}")

        raise RetryableJobError(last_error)
