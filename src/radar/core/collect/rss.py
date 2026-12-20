"""RSS/Atom adapter built on feedparser."""

from __future__ import annotations

import email.utils
import hashlib
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.sax import SAXParseException

import feedparser

from radar.core.contracts import FetchResult, FetchState, RawEntry, SourceRef
from radar.core.errors import RetryableJobError

RSS_ACCEPT = (
    "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"
)


def canonicalize_url(url: str) -> str:
    """Lower-case scheme/host, drop fragment and tracking query params, normalize slash."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
    ]
    query = urlencode(sorted(query_pairs))
    return urlunsplit((scheme, netloc, path, query, ""))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, time.struct_time):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_entry_datetime(entry: Mapping[str, Any]) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(key)
        if parsed is None:
            continue
        try:
            return datetime(
                int(parsed[0]),
                int(parsed[1]),
                int(parsed[2]),
                int(parsed[3]),
                int(parsed[4]),
                int(parsed[5]),
                tzinfo=UTC,
            )
        except TypeError, ValueError, IndexError:
            continue
    raw = entry.get("published") or entry.get("updated")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed_dt = email.utils.parsedate_to_datetime(raw.strip())
        except TypeError, ValueError, OverflowError:
            return None
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=UTC)
        return parsed_dt.astimezone(UTC)
    return None


def _entry_author(entry: Mapping[str, Any]) -> str | None:
    for key in ("author", "dc_creator", "creator"):
        author = _optional_str(entry.get(key))
        if author:
            return author
    detail = entry.get("author_detail")
    if isinstance(detail, Mapping):
        return _optional_str(detail.get("name"))
    return None


def _external_id(entry: Mapping[str, Any], url: str | None, title: str | None) -> str | None:
    for key in ("id", "guid"):
        raw = entry.get(key)
        if raw is not None:
            text = str(raw).strip()
            if text:
                return text
    if url:
        return _sha256(canonicalize_url(url))
    if title or entry.get("published") or entry.get("updated"):
        published = str(entry.get("published") or entry.get("updated") or "")
        material = f"{title or ''}|{published}"
        return _sha256(material)
    return None


class RssAdapter:
    name = "rss"

    async def fetch(self, source: SourceRef, state: FetchState, http: Any) -> FetchResult:
        response = await http.get(
            source.endpoint,
            etag=state.etag,
            last_modified=state.last_modified,
            headers={"Accept": RSS_ACCEPT},
        )
        if response.status == 304:
            return FetchResult(
                not_modified=True,
                entries=[],
                state=FetchState(
                    etag=state.etag,
                    last_modified=state.last_modified,
                    cursor=dict(state.cursor),
                ),
            )

        parsed = feedparser.parse(response.content)
        entries_raw = parsed.get("entries") or []
        bozo_exception = parsed.get("bozo_exception")
        if parsed.get("bozo") and (
            not entries_raw or isinstance(bozo_exception, SAXParseException)
        ):
            raise RetryableJobError(f"Failed to parse feed {source.endpoint}: {bozo_exception!r}")

        by_id: dict[str, RawEntry] = {}
        for raw_entry in entries_raw:
            if not isinstance(raw_entry, Mapping):
                continue
            entry = cast(Mapping[str, Any], raw_entry)
            url = _optional_str(entry.get("link"))
            title = _optional_str(entry.get("title"))
            external_id = _external_id(entry, url, title)
            if external_id is None:
                continue
            summary = _optional_str(entry.get("summary")) or _optional_str(entry.get("description"))
            payload_raw = _jsonable(dict(entry))
            if not isinstance(payload_raw, dict):
                payload_raw = {"value": payload_raw}
            payload = cast(dict[str, Any], payload_raw)
            by_id[external_id] = RawEntry(
                external_id=external_id,
                url=url,
                title=title,
                summary=summary,
                author=_entry_author(entry),
                published_at=_parse_entry_datetime(entry),
                payload=payload,
            )

        return FetchResult(
            not_modified=False,
            entries=list(by_id.values()),
            state=FetchState(
                etag=response.headers.get("etag"),
                last_modified=response.headers.get("last-modified"),
                cursor=dict(state.cursor),
            ),
        )
