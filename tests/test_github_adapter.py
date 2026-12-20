from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from radar.core.collect.github_releases import GitHubReleasesAdapter
from radar.core.collect.http import AsyncHttpClient
from radar.core.config import Settings
from radar.core.contracts import FetchState, SourceRef
from radar.core.errors import RetryableJobError

ENDPOINT = "https://api.github.com/repos/owner/repo"


def _release(
    release_id: int,
    *,
    tag: str | None = None,
    name: str | None = None,
    prerelease: bool = False,
    draft: bool = False,
    body: str = "body",
    author: str = "alice",
    published_at: str | None = "2026-12-20T07:00:00Z",
) -> dict[str, Any]:
    return {
        "id": release_id,
        "tag_name": tag or f"v{release_id}",
        "name": name,
        "html_url": f"https://github.com/owner/repo/releases/tag/v{release_id}",
        "body": body,
        "draft": draft,
        "prerelease": prerelease,
        "author": {"login": author},
        "published_at": published_at,
        "created_at": "2026-12-19T00:00:00Z",
    }


def _source(options: dict[str, Any] | None = None) -> SourceRef:
    return SourceRef(
        id="gh",
        endpoint=ENDPOINT,
        options=options if options is not None else {"token_env": None},
    )


def _client(settings: Settings, handler: Any) -> AsyncHttpClient:
    return AsyncHttpClient(settings, transport=httpx.MockTransport(handler))


async def test_github_filters_drafts_and_prereleases(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TEST_TOKEN", "secret-token")
    requests: list[httpx.Request] = []
    releases = [
        _release(1, name="Stable release", body="stable body"),
        _release(2, prerelease=True),
        _release(3, draft=True),
        _release(4, name=None, tag="v4.0.0", published_at=None),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=releases,
            headers={"ETag": '"gh-etag"', "Last-Modified": "LM"},
        )

    client = _client(settings, handler)
    try:
        result = await GitHubReleasesAdapter().fetch(
            _source({"include_prereleases": False, "max_pages": 3, "token_env": "GH_TEST_TOKEN"}),
            FetchState(),
            client,
        )
    finally:
        await client.aclose()

    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == "/repos/owner/repo/releases"
    assert request.url.params["per_page"] == "30"
    assert request.url.params["page"] == "1"
    assert request.headers["authorization"] == "Bearer secret-token"
    assert request.headers["accept"] == "application/vnd.github+json"
    assert request.headers["x-github-api-version"] == "2022-11-28"

    assert result.not_modified is False
    assert result.state.etag == '"gh-etag"'
    assert result.state.last_modified == "LM"
    assert [entry.external_id for entry in result.entries] == ["1", "4"]

    first, fourth = result.entries
    assert first.url == "https://github.com/owner/repo/releases/tag/v1"
    assert first.title == "Stable release"
    assert first.summary == "stable body"
    assert first.author == "alice"
    assert first.published_at == datetime(2026, 12, 20, 7, 0, 0, tzinfo=UTC)
    assert first.payload["id"] == 1
    assert json.dumps(first.payload)
    assert fourth.title == "v4.0.0"
    assert fourth.published_at == datetime(2026, 12, 19, 0, 0, 0, tzinfo=UTC)


async def test_github_include_prereleases_option(settings: Settings) -> None:
    releases = [_release(1), _release(2, prerelease=True)]

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=releases)

    client = _client(settings, handler)
    try:
        result = await GitHubReleasesAdapter().fetch(
            _source({"include_prereleases": True, "token_env": None}),
            FetchState(),
            client,
        )
    finally:
        await client.aclose()
    assert [entry.external_id for entry in result.entries] == ["1", "2"]


async def test_github_304_keeps_state(settings: Settings) -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({key.lower(): value for key, value in request.headers.items()})
        return httpx.Response(304)

    client = _client(settings, handler)
    try:
        result = await GitHubReleasesAdapter().fetch(
            _source(),
            FetchState(etag='"old"', last_modified="old-lm", cursor={"c": 1}),
            client,
        )
    finally:
        await client.aclose()

    assert result.not_modified is True
    assert result.entries == []
    assert result.state.etag == '"old"'
    assert result.state.last_modified == "old-lm"
    assert result.state.cursor == {"c": 1}
    assert seen_headers["if-none-match"] == '"old"'
    assert seen_headers["if-modified-since"] == "old-lm"


async def test_github_pagination_stops_at_known_id(settings: Settings) -> None:
    page1 = [_release(100 + index) for index in range(30)]
    page2 = [_release(43), _release(42), _release(41)]
    requested_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params["page"]
        requested_pages.append(page)
        return httpx.Response(200, json=page1 if page == "1" else page2)

    client = _client(settings, handler)
    try:
        result = await GitHubReleasesAdapter().fetch(
            _source({"max_pages": 5, "token_env": None}),
            FetchState(known_external_ids=frozenset({"42"})),
            client,
        )
    finally:
        await client.aclose()

    assert requested_pages == ["1", "2"]
    assert len(result.entries) == 33
    assert result.entries[-1].external_id == "41"


async def test_github_pagination_respects_max_pages(settings: Settings) -> None:
    requested_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        requested_pages.append(str(page))
        offset = (page - 1) * 30
        return httpx.Response(200, json=[_release(offset + i + 1) for i in range(30)])

    client = _client(settings, handler)
    try:
        result = await GitHubReleasesAdapter().fetch(
            _source({"max_pages": 2, "token_env": None}),
            FetchState(),
            client,
        )
    finally:
        await client.aclose()

    assert requested_pages == ["1", "2"]
    assert len(result.entries) == 60


async def test_github_stops_when_first_page_has_known_id(settings: Settings) -> None:
    requested_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_pages.append(request.url.params["page"])
        return httpx.Response(200, json=[_release(1), _release(2)])

    client = _client(settings, handler)
    try:
        await GitHubReleasesAdapter().fetch(
            _source({"max_pages": 3, "token_env": None}),
            FetchState(known_external_ids=frozenset({"1"})),
            client,
        )
    finally:
        await client.aclose()
    assert requested_pages == ["1"]


@pytest.mark.parametrize("content", [b"not json", b"{}", b'"string"'])
async def test_github_invalid_json_is_retryable(settings: Settings, content: bytes) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, content=content)

    client = _client(settings, handler)
    try:
        with pytest.raises(RetryableJobError):
            await GitHubReleasesAdapter().fetch(_source(), FetchState(), client)
    finally:
        await client.aclose()


async def test_github_token_not_sent_without_env(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GH_MISSING_TOKEN", raising=False)
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[])

    client = _client(settings, handler)
    try:
        await GitHubReleasesAdapter().fetch(
            _source({"token_env": "GH_MISSING_TOKEN"}),
            FetchState(),
            client,
        )
    finally:
        await client.aclose()
    assert seen_auth == [None]
