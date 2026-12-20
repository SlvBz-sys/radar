from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import httpx
import pytest

from radar.core.collect.http import AsyncHttpClient
from radar.core.collect.rss import RssAdapter, canonicalize_url
from radar.core.config import Settings
from radar.core.contracts import FetchState, SourceRef
from radar.core.errors import RetryableJobError

RSS_TWO = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel>
  <title>Example</title>
  <link>https://example.com</link>
  <description>Example feed</description>
  <item>
    <title>First Post</title>
    <link>https://example.com/post-1?utm_source=test#fragment</link>
    <guid isPermaLink="false">guid-1</guid>
    <description>Summary one</description>
    <pubDate>Sun, 20 Dec 2026 07:00:00 GMT</pubDate>
    <dc:creator>Alice</dc:creator>
  </item>
  <item>
    <title>Second Post</title>
    <link>https://example.com/post-2</link>
    <description>Summary two</description>
    <pubDate>Sun, 20 Dec 2026 08:00:00 +0300</pubDate>
  </item>
</channel>
</rss>
"""

RSS_FALLBACKS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
<channel>
  <title>Fallbacks</title>
  <link>https://example.com</link>
  <description>Fallbacks</description>
  <item>
    <title>Link only</title>
    <link>https://example.com/a/?utm_medium=x#top</link>
  </item>
  <item>
    <title>Title only</title>
    <pubDate>Sun, 20 Dec 2026 07:00:00 GMT</pubDate>
  </item>
  <item>
    <guid>same</guid>
    <title>Duplicate old</title>
    <link>https://example.com/dup</link>
  </item>
  <item>
    <guid>same</guid>
    <title>Duplicate new</title>
    <link>https://example.com/dup</link>
  </item>
</channel>
</rss>
"""


def _client(settings: Settings, handler: object) -> AsyncHttpClient:
    return AsyncHttpClient(settings, transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


def _source(endpoint: str = "https://example.com/feed") -> SourceRef:
    return SourceRef(id="test", endpoint=endpoint, options={})


def test_canonicalize_url() -> None:
    url = "HTTPS://Example.COM:443/path/?utm_source=x&b=2&a=1#frag"
    assert canonicalize_url(url) == "https://example.com:443/path?a=1&b=2"
    assert canonicalize_url("https://example.com") == "https://example.com/"


async def test_rss_parses_entries_and_state(settings: Settings) -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({key.lower(): value for key, value in request.headers.items()})
        return httpx.Response(
            200,
            content=RSS_TWO,
            headers={"ETag": '"feed-1"', "Last-Modified": "Sun, 20 Dec 2026 07:00:00 GMT"},
        )

    client = _client(settings, handler)
    try:
        result = await RssAdapter().fetch(_source(), FetchState(), client)
    finally:
        await client.aclose()

    assert result.not_modified is False
    assert result.state.etag == '"feed-1"'
    assert result.state.last_modified == "Sun, 20 Dec 2026 07:00:00 GMT"
    assert "if-none-match" not in seen_headers
    assert "if-modified-since" not in seen_headers
    assert "application/rss+xml" in seen_headers["accept"]

    assert len(result.entries) == 2
    first, second = result.entries
    assert first.external_id == "guid-1"
    assert first.url == "https://example.com/post-1?utm_source=test#fragment"
    assert first.title == "First Post"
    assert first.summary == "Summary one"
    assert first.author == "Alice"
    assert first.published_at == datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)
    assert first.payload["title"] == "First Post"
    assert json.dumps(first.payload)  # payload is JSON-serializable

    expected_id = hashlib.sha256(
        canonicalize_url("https://example.com/post-2").encode("utf-8")
    ).hexdigest()
    assert second.external_id == expected_id
    assert second.title == "Second Post"
    assert second.published_at == datetime(2026, 12, 20, 5, 0, 0, tzinfo=UTC)
    assert second.summary == "Summary two"


async def test_rss_304_keeps_state(settings: Settings) -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({key.lower(): value for key, value in request.headers.items()})
        return httpx.Response(304)

    client = _client(settings, handler)
    try:
        result = await RssAdapter().fetch(
            _source(),
            FetchState(etag='"e-old"', last_modified="LM", cursor={"k": "v"}),
            client,
        )
    finally:
        await client.aclose()

    assert result.not_modified is True
    assert result.entries == []
    assert result.state.etag == '"e-old"'
    assert result.state.last_modified == "LM"
    assert result.state.cursor == {"k": "v"}
    assert seen_headers["if-none-match"] == '"e-old"'
    assert seen_headers["if-modified-since"] == "LM"


async def test_rss_external_id_fallbacks_and_duplicate_last_wins(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=RSS_FALLBACKS)

    client = _client(settings, handler)
    try:
        result = await RssAdapter().fetch(_source(), FetchState(), client)
    finally:
        await client.aclose()

    by_title = {entry.title: entry for entry in result.entries}
    assert len(result.entries) == 3
    assert "Duplicate old" not in by_title
    assert by_title["Duplicate new"].external_id == "same"
    assert (
        by_title["Link only"].external_id
        == hashlib.sha256(
            canonicalize_url("https://example.com/a/?utm_medium=x#top").encode()
        ).hexdigest()
    )
    title_only = by_title["Title only"]
    assert title_only.external_id != ""
    assert len(title_only.external_id) == 64
    assert title_only.published_at == datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)


async def test_rss_empty_valid_feed(settings: Settings) -> None:
    empty = b'<?xml version="1.0"?><rss version="2.0"><channel><title>E</title></channel></rss>'

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=empty)

    client = _client(settings, handler)
    try:
        result = await RssAdapter().fetch(_source(), FetchState(), client)
    finally:
        await client.aclose()
    assert result.not_modified is False
    assert result.entries == []


async def test_rss_broken_xml_raises_retryable(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=b"<rss><channel><item>broken")

    client = _client(settings, handler)
    try:
        with pytest.raises(RetryableJobError, match="Failed to parse feed"):
            await RssAdapter().fetch(_source(), FetchState(), client)
    finally:
        await client.aclose()
