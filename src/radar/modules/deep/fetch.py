"""Safe web page downloading and readable-text extraction for deep research."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import socket
import warnings
from collections.abc import Callable, Sequence
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

MAX_REDIRECTS = 3
USER_AGENT = "Radar/0.1.0 (+personal research)"
SPACE_RE = re.compile(r"\s+")
SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")


class PageFetchError(Exception):
    """Page could not be safely fetched or contained no readable text."""


Resolver = Callable[[str], Sequence[str]]


def _default_resolve(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _resolve_ips(host: str, resolver: Resolver | None) -> list[str]:
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        return [str(literal)]
    resolve = resolver if resolver is not None else _default_resolve
    try:
        return [str(ip) for ip in resolve(host)]
    except (OSError, UnicodeError) as exc:
        raise PageFetchError(f"DNS resolution failed for {host!r}: {exc}") from exc


def _check_public_ip(ip_text: str, host: str) -> None:
    try:
        addr = ipaddress.ip_address(ip_text.split("%", 1)[0])
    except ValueError as exc:
        raise PageFetchError(f"Invalid IP address {ip_text!r} for {host!r}") from exc
    if (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    ):
        raise PageFetchError(f"Blocked non-public address {addr} for host {host!r}")


def validate_public_url(url: str, *, resolver: Resolver | None = None) -> None:
    """Reject non-http(s) URLs, credentials and hosts resolving to private IPs."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise PageFetchError(f"Invalid URL: {url!r}") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise PageFetchError(f"Unsupported URL: {url!r}")
    if parts.username is not None or parts.password is not None:
        raise PageFetchError("URLs with credentials are not allowed")
    if port is not None and not (1 <= port <= 65535):
        raise PageFetchError(f"Invalid port in URL: {url!r}")
    ips = _resolve_ips(parts.hostname, resolver)
    if not ips:
        raise PageFetchError(f"DNS returned no addresses for {parts.hostname!r}")
    for ip in ips:
        _check_public_ip(ip, parts.hostname)


class _FallbackHTMLText(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg"}
    _BREAK = {
        "p",
        "br",
        "div",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "article",
        "section",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        name = tag.lower()
        if name in self._SKIP:
            self._skip_depth += 1
        elif self._skip_depth == 0 and name in self._BREAK:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and name in self._BREAK:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _trafilatura_extract(markup: str) -> str | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import trafilatura
    except ImportError:  # pragma: no cover - dependency is declared, defensive fallback
        return None
    logging.getLogger("trafilatura").setLevel(logging.CRITICAL)
    try:
        return trafilatura.extract(
            markup,
            output_format="txt",
            include_comments=False,
            include_tables=False,
            favor_precision=True,
            deduplicate=True,
        )
    except Exception:
        return None


def extract_page_text(markup: str, *, max_chars: int) -> str:
    """Extract readable text from HTML/plain content and truncate to max_chars."""
    if not markup:
        return ""
    looks_like_html = (
        "<html" in markup[:500].lower()
        or "<body" in markup[:500].lower()
        or bool(TAG_RE.search(markup))
    )
    extracted = ""
    if looks_like_html:
        if len(markup) >= 400:
            extracted = _trafilatura_extract(markup) or ""
        if not extracted.strip():
            parser = _FallbackHTMLText()
            try:
                parser.feed(markup)
                parser.close()
            except Exception:
                cleaned = SCRIPT_STYLE_RE.sub(" ", markup)
                cleaned = TAG_RE.sub(" ", cleaned)
                extracted = html.unescape(cleaned)
            else:
                extracted = parser.text()
    else:
        extracted = html.unescape(markup)
    text = SPACE_RE.sub(" ", extracted).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "…"
    return text


def _decode_body(raw: bytes, content_type: str) -> str:
    charset = "utf-8"
    match = re.search(r"charset=([\w.-]+)", content_type, re.IGNORECASE)
    if match:
        charset = match.group(1)
    try:
        return raw.decode(charset, "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


async def fetch_page_text(
    url: str,
    *,
    max_chars: int,
    max_bytes: int = 2_000_000,
    timeout_seconds: float = 15.0,
    max_redirects: int = MAX_REDIRECTS,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: Resolver | None = None,
) -> str:
    """Fetch a public page with manual redirect checks and extract readable text."""
    current = url
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "ru,en;q=0.8",
    }
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=False,
        transport=transport,
    ) as client:
        for hop in range(max_redirects + 1):
            await asyncio.to_thread(validate_public_url, current, resolver=resolver)
            try:
                async with client.stream("GET", current, headers=headers) as response:
                    status = response.status_code
                    if status in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise PageFetchError(f"Redirect without Location from {current}")
                        if hop >= max_redirects:
                            raise PageFetchError(f"Too many redirects for {url}")
                        current = urljoin(current, location)
                        continue
                    if status != 200:
                        raise PageFetchError(f"HTTP {status} for {current}")
                    content_type = response.headers.get("content-type", "").lower()
                    if content_type and not any(
                        allowed in content_type
                        for allowed in ("text/html", "application/xhtml", "text/plain")
                    ):
                        raise PageFetchError(
                            f"Unsupported content type {content_type.split(';', 1)[0]!r} "
                            f"for {current}"
                        )
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > max_bytes:
                            raise PageFetchError(
                                f"Response from {current} exceeds {max_bytes} bytes"
                            )
                    raw = bytes(chunks)
            except PageFetchError:
                raise
            except httpx.TimeoutException as exc:
                raise PageFetchError(f"Timeout fetching {current}") from exc
            except httpx.HTTPError as exc:
                raise PageFetchError(
                    f"HTTP error fetching {current}: {type(exc).__name__}: {exc}"
                ) from exc

            text = extract_page_text(_decode_body(raw, content_type), max_chars=max_chars)
            if not text:
                raise PageFetchError(f"No readable text on {current}")
            return text
    raise PageFetchError(f"Too many redirects for {url}")
