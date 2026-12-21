from __future__ import annotations

from pathlib import Path

import pytest

from radar.core.errors import ConfigError
from radar.modules.processing.config import ProcessingConfig
from radar.modules.processing.extract import extract_document
from radar.modules.processing.models import RawItem
from radar.modules.processing.taxonomy import load_taxonomy
from radar.modules.processing.text import (
    body_shingles,
    canonicalize_url,
    clean_html_text,
    detect_language,
    jaccard,
    load_stopwords,
    mixed_similarity,
    sha256_hex,
    stem_token,
    title_shingles,
    tokenize,
)

MODULE_DIR = Path(__file__).resolve().parents[1] / "src" / "radar" / "modules" / "processing"


@pytest.fixture(scope="module")
def stopwords() -> frozenset[str]:
    return load_stopwords(MODULE_DIR / "stopwords.yaml")


def test_canonicalize_url_strips_tracking_sorts_query_and_normalizes() -> None:
    assert (
        canonicalize_url("HTTPS://Example.COM:443/Path/?utm_source=x&b=2&a=1&fbclid=abc#fragment")
        == "https://example.com/Path?a=1&b=2"
    )
    assert canonicalize_url("http://example.com/") == "http://example.com/"
    assert canonicalize_url("http://example.com") == "http://example.com/"
    assert canonicalize_url("http://example.com:8080/a/") == "http://example.com:8080/a"
    assert canonicalize_url("ftp://example.com/file") is None
    assert canonicalize_url("not a url") is None
    assert canonicalize_url(None) is None
    assert canonicalize_url("") is None


def test_clean_html_text_strips_markup_scripts_and_limits_length() -> None:
    html = (
        "<html><head><style>.x{color:red}</style></head><body>"
        "<h1>Proxmox VE 9.0</h1><p>New <b>LXC</b> features &amp; ZFS support.</p>"
        "<script>alert('bad')</script></body></html>"
    )
    cleaned = clean_html_text(html, max_chars=200)
    assert "Proxmox VE 9.0" in cleaned
    assert "New LXC" in cleaned
    assert "ZFS support" in cleaned
    assert "<" not in cleaned
    assert "alert" not in cleaned
    assert "color:red" not in cleaned

    assert (
        clean_html_text("  plain   text\n with  spaces ", max_chars=100) == "plain text with spaces"
    )
    assert clean_html_text("<p>short</p>", max_chars=5) == "short"
    long_text = clean_html_text("<p>" + "x" * 300 + "</p>", max_chars=50)
    assert len(long_text) <= 50


def test_detect_language() -> None:
    assert detect_language("OpenAI released a new model for developers") == "en"
    assert detect_language("Вышло обновление ядра Linux для серверов") == "ru"
    assert detect_language("12345 !!!") == "unknown"
    assert detect_language("English текст mixed together") == "en"
    assert detect_language("Смешанный English текст на русском") == "ru"


def test_tokenize_stopwords_and_stemming(stopwords: frozenset[str]) -> None:
    tokens = tokenize("The releases are released by OpenAI with new models", stopwords)
    assert "the" not in tokens
    assert "are" not in tokens
    assert "releas" in tokens
    assert tokens.count("releas") == 2  # releases/released normalize to the same stem
    assert "model" in tokens
    assert stem_token("servers") == "server"
    assert stem_token("серверы") == "сервер"
    assert stem_token("сервер") == "сервер"
    ru_tokens = tokenize("Новые серверы Proxmox для дома", stopwords)
    assert "сервер" in ru_tokens
    assert "proxmox" in ru_tokens


def test_shingles_jaccard_and_mixed_similarity(stopwords: frozenset[str]) -> None:
    tokens_a = tokenize("Proxmox VE 9.0 brings new LXC and ZFS features", stopwords)
    tokens_b = tokenize("Proxmox VE 9.0 brings new LXC and ZFS features", stopwords)
    tokens_c = tokenize("Kubernetes networking changes for cloud clusters", stopwords)
    title_a = title_shingles(tokens_a)
    title_b = title_shingles(tokens_b)
    title_c = title_shingles(tokens_c)
    body_a = body_shingles(tokens_a)
    body_b = body_shingles(tokens_b)
    body_c = body_shingles(tokens_c)

    assert jaccard(title_a, title_b) == 1.0
    assert jaccard(title_a, title_c) == 0.0
    assert jaccard(frozenset(), title_a) == 0.0
    assert (
        mixed_similarity(
            left_title=title_a, left_body=body_a, right_title=title_b, right_body=body_b
        )
        == 1.0
    )
    assert (
        mixed_similarity(
            left_title=title_a, left_body=body_a, right_title=title_c, right_body=body_c
        )
        == 0.0
    )
    assert title_shingles(tokenize("AI", stopwords)) == frozenset({"ai"})
    assert body_shingles(("one", "two")) == frozenset({"one", "two"})
    assert sha256_hex("abc") == sha256_hex("abc")
    assert sha256_hex("abc") != sha256_hex("abd")


def test_extract_document_drops_boilerplate_summary(
    stopwords: frozenset[str],
) -> None:
    from datetime import UTC, datetime

    taxonomy = load_taxonomy(MODULE_DIR / "taxonomy.yaml", stopwords)
    raw = RawItem(
        id=1,
        source_id="hn",
        external_id="e1",
        url="https://news.ycombinator.com/item?id=1",
        title="Proxmox VE 9.3 released",
        summary='<a href="https://news.ycombinator.com/item?id=1">Comments</a>',
        author=None,
        published_at=datetime(2026, 12, 21, 4, 0, tzinfo=UTC),
        first_seen_at=datetime(2026, 12, 21, 4, 0, tzinfo=UTC),
        revision=1,
        raw_payload="{}",
    )
    doc = extract_document(
        raw,
        source_tags=("homelab",),
        taxonomy=taxonomy,
        stopwords=stopwords,
        config=ProcessingConfig(),
        now=datetime(2026, 12, 21, 4, 0, tzinfo=UTC),
    )
    assert doc.clean_text == ""
    assert doc.title_clean == "Proxmox VE 9.3 released"


def test_load_stopwords_errors(tmp_path: Path) -> None:
    bad = tmp_path / "stopwords.yaml"
    bad.write_text("version: 1\nen: not-a-list\nru: []\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="must be a list"):
        load_stopwords(bad)
    missing = tmp_path / "missing.yaml"
    with pytest.raises(ConfigError, match="Cannot load stopwords"):
        load_stopwords(missing)
