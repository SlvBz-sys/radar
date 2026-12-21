from __future__ import annotations

import httpx
import pytest

from radar.modules.deep.fetch import (
    PageFetchError,
    extract_page_text,
    fetch_page_text,
    validate_public_url,
)

PUBLIC = ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]


def _resolver(host: str) -> list[str]:
    if host in ("example.com", "example.org", "news.example"):
        return PUBLIC
    if host == "private.example":
        return ["127.0.0.1"]
    if host == "mixed.example":
        return ["93.184.216.34", "10.0.0.5"]
    raise OSError(f"unknown host {host}")


def test_validate_public_url_blocks_private_and_bad_urls() -> None:
    validate_public_url("https://example.com/path", resolver=_resolver)
    validate_public_url("http://example.org:8080/a?b=1", resolver=_resolver)
    for url in (
        "ftp://example.com/file",
        "file:///etc/passwd",
        "http://user:pass@example.com/",
        "http:///nohost",
        "http://example.com:99999/",
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://localhost/",
        "http://private.example/",
        "http://mixed.example/",
    ):
        with pytest.raises(PageFetchError):
            validate_public_url(url, resolver=_resolver)


def test_extract_page_text_variants() -> None:
    html = (
        "<html><head><title>T</title><style>.x{color:red}</style></head>"
        "<body><script>alert(1)</script><h1>Title</h1>"
        "<p>First paragraph with <b>bold</b> text.</p><p>Second paragraph.</p></body></html>"
    )
    text = extract_page_text(html, max_chars=1000)
    assert "Title" in text
    assert "First paragraph with bold text." in text
    assert "alert" not in text
    assert "color:red" not in text
    assert extract_page_text("plain   text\n\nhere", max_chars=100) == "plain text here"
    truncated = extract_page_text("a" * 50, max_chars=10)
    assert len(truncated) <= 11
    assert truncated.endswith("…")
    # Larger article goes through trafilatura with the same clean result.
    article = (
        "<html><body><article><h1>Deep page</h1>"
        "<p>" + ("Proxmox VE 9.3 improves LXC and ZFS. " * 8) + "</p>"
        "<p>Second paragraph with details for the reader.</p>"
        "</article></body></html>"
    )
    extracted = extract_page_text(article, max_chars=800)
    assert "Proxmox VE 9.3 improves LXC and ZFS." in extracted
    assert "Second paragraph" in extracted


async def test_fetch_page_text_extracts_public_page() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=(
                "<html><body><article><h1>Proxmox VE 9.3</h1>"
                "<p>Proxmox VE 9.3 brings new LXC features and ZFS fixes. "
                + "More details about the release are available in the announcement. " * 10
                + "</p></article></body></html>"
            ).encode(),
        )

    text = await fetch_page_text(
        "https://example.com/pve93",
        max_chars=400,
        transport=httpx.MockTransport(handler),
        resolver=_resolver,
    )
    assert calls == ["https://example.com/pve93"]
    assert "Proxmox VE 9.3" in text
    assert "LXC features" in text
    assert len(text) <= 401


async def test_fetch_page_text_follows_safe_redirect_and_blocks_private_redirect() -> None:
    calls: list[str] = []

    def safe_handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "https://example.org/final"})
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            content=b"Final page text that is long enough.",
        )

    text = await fetch_page_text(
        "https://example.com/start",
        max_chars=200,
        transport=httpx.MockTransport(safe_handler),
        resolver=_resolver,
    )
    assert calls == ["https://example.com/start", "https://example.org/final"]
    assert text == "Final page text that is long enough."

    seen: list[str] = []

    def private_redirect(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

    with pytest.raises(PageFetchError, match="Blocked non-public address"):
        await fetch_page_text(
            "https://example.com/start",
            max_chars=200,
            transport=httpx.MockTransport(private_redirect),
            resolver=_resolver,
        )
    assert seen == ["https://example.com/start"]

    no_location = httpx.MockTransport(lambda request: httpx.Response(302))
    with pytest.raises(PageFetchError, match="Redirect without Location"):
        await fetch_page_text(
            "https://example.com/start",
            max_chars=200,
            transport=no_location,
            resolver=_resolver,
        )


async def test_fetch_page_text_errors_size_content_type_and_timeout() -> None:
    def too_big(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            content=b"x" * 500,
        )

    with pytest.raises(PageFetchError, match="exceeds 100 bytes"):
        await fetch_page_text(
            "https://example.com/big",
            max_chars=100,
            max_bytes=100,
            transport=httpx.MockTransport(too_big),
            resolver=_resolver,
        )

    def not_found(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(404, text="missing")

    with pytest.raises(PageFetchError, match="HTTP 404"):
        await fetch_page_text(
            "https://example.com/missing",
            max_chars=100,
            transport=httpx.MockTransport(not_found),
            resolver=_resolver,
        )

    def image(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"png")

    with pytest.raises(PageFetchError, match="Unsupported content type"):
        await fetch_page_text(
            "https://example.com/img",
            max_chars=100,
            transport=httpx.MockTransport(image),
            resolver=_resolver,
        )

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(PageFetchError, match="Timeout"):
        await fetch_page_text(
            "https://example.com/slow",
            max_chars=100,
            transport=httpx.MockTransport(timeout),
            resolver=_resolver,
        )

    def empty(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html></html>")

    with pytest.raises(PageFetchError, match="No readable text"):
        await fetch_page_text(
            "https://example.com/empty",
            max_chars=100,
            transport=httpx.MockTransport(empty),
            resolver=_resolver,
        )
