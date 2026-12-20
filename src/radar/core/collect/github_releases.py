"""GitHub Releases adapter (REST API v3, first N pages, conditional GET on page 1)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any, cast

from radar.core.contracts import FetchResult, FetchState, RawEntry, SourceRef
from radar.core.errors import RetryableJobError

PER_PAGE = 30
GITHUB_ACCEPT = "application/vnd.github+json"
GITHUB_API_VERSION = "2022-11-28"


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_github_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _bool_option(options: Any, key: str, default: bool) -> bool:
    if isinstance(options, dict):
        value = options.get(key, default)
        if isinstance(value, bool):
            return value
    return default


def _int_option(options: Any, key: str, default: int, minimum: int, maximum: int) -> int:
    if isinstance(options, dict):
        value = options.get(key, default)
        if isinstance(value, int) and not isinstance(value, bool):
            return max(minimum, min(value, maximum))
    return default


def _str_option(options: Any, key: str) -> str | None:
    if isinstance(options, dict):
        value = options.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if value is None:
            return None
    return None


class GitHubReleasesAdapter:
    name = "github_releases"

    async def fetch(self, source: SourceRef, state: FetchState, http: Any) -> FetchResult:
        include_prereleases = _bool_option(source.options, "include_prereleases", False)
        max_pages = _int_option(source.options, "max_pages", 3, 1, 10)
        token_env = _str_option(source.options, "token_env")
        token = os.environ.get(token_env) if token_env else None

        base = source.endpoint.rstrip("/")
        entries: list[RawEntry] = []
        new_etag: str | None = state.etag
        new_last_modified: str | None = state.last_modified

        for page in range(1, max_pages + 1):
            url = f"{base}/releases?per_page={PER_PAGE}&page={page}"
            headers: dict[str, str] = {
                "Accept": GITHUB_ACCEPT,
                "X-GitHub-Api-Version": GITHUB_API_VERSION,
            }
            if token:
                headers["Authorization"] = f"Bearer {token}"

            response = await http.get(
                url,
                etag=state.etag if page == 1 else None,
                last_modified=state.last_modified if page == 1 else None,
                headers=headers,
            )
            if response.status == 304:
                if page == 1:
                    return FetchResult(
                        not_modified=True,
                        entries=[],
                        state=FetchState(
                            etag=state.etag,
                            last_modified=state.last_modified,
                            cursor=dict(state.cursor),
                        ),
                    )
                break

            try:
                parsed: object = json.loads(response.content)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise RetryableJobError(f"Invalid JSON from GitHub releases {url}: {exc}") from exc
            if not isinstance(parsed, list):
                raise RetryableJobError(f"GitHub releases response is not a list: {url}")
            releases = parsed

            if page == 1:
                new_etag = response.headers.get("etag")
                new_last_modified = response.headers.get("last-modified")

            raw_ids = [
                str(item.get("id"))
                for item in releases
                if isinstance(item, dict) and item.get("id") is not None
            ]
            for item in releases:
                if not isinstance(item, dict):
                    continue
                release = cast(dict[str, Any], item)
                release_id = release.get("id")
                if release_id is None:
                    continue
                if release.get("draft") is True:
                    continue
                if release.get("prerelease") is True and not include_prereleases:
                    continue

                external_id = str(release_id)
                author_raw = release.get("author")
                author = None
                if isinstance(author_raw, dict):
                    login = author_raw.get("login")
                    if isinstance(login, str) and login:
                        author = login

                entries.append(
                    RawEntry(
                        external_id=external_id,
                        url=_optional_str(release.get("html_url")),
                        title=_optional_str(release.get("name"))
                        or _optional_str(release.get("tag_name")),
                        summary=_optional_str(release.get("body")),
                        author=author,
                        published_at=_parse_github_datetime(release.get("published_at"))
                        or _parse_github_datetime(release.get("created_at")),
                        payload=release,
                    )
                )

            all_new = all(release_id not in state.known_external_ids for release_id in raw_ids)
            if not all_new or len(releases) < PER_PAGE:
                break

        return FetchResult(
            not_modified=False,
            entries=entries,
            state=FetchState(
                etag=new_etag,
                last_modified=new_last_modified,
                cursor=dict(state.cursor),
            ),
        )
