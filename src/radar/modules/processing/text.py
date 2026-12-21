"""Deterministic text cleaning, URL canonicalization, tokenization and shingles."""

from __future__ import annotations

import hashlib
import html
import logging
import re
import unicodedata
import warnings
from collections.abc import Iterable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml

from radar.core.errors import ConfigError

TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
HTML_TAG_RE = re.compile(r"<\s*/?\s*[A-Za-z][^>]*>")
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
LATIN_RE = re.compile(r"[A-Za-z]")
SPACE_RE = re.compile(r"\s+")

TRACKING_QUERY_KEYS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "yclid",
    }
)

_RU_ENDINGS = (
    "иями",
    "ями",
    "ами",
    "ого",
    "его",
    "ому",
    "ему",
    "ыми",
    "ими",
    "ией",
    "ей",
    "ой",
    "ий",
    "ый",
    "ая",
    "яя",
    "ое",
    "ее",
    "ые",
    "ие",
    "ую",
    "юю",
    "ов",
    "ев",
    "ам",
    "ям",
    "ах",
    "ях",
    "ом",
    "ем",
    "а",
    "я",
    "о",
    "е",
    "ы",
    "и",
    "у",
    "ю",
    "ь",
)


def normalize_whitespace(text: str) -> str:
    """Unicode NFKC, drop control characters, collapse whitespace."""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    normalized = "".join(char if char in "\n\t" or ord(char) >= 32 else " " for char in normalized)
    return SPACE_RE.sub(" ", normalized).strip()


class _FallbackHTMLText(HTMLParser):
    """Minimal deterministic HTML-to-text parser used when trafilatura yields nothing."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag.lower() in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and tag.lower() in {
            "p",
            "br",
            "div",
            "li",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
        }:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0:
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
    # trafilatura emits ERROR logs for harmless short feed fragments; the structured radar
    # log must stay clean, so library diagnostics are disabled for this process.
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


def clean_html_text(raw: str | None, *, max_chars: int) -> str:
    """Turn HTML/plain text into deterministic plain text, truncated to max_chars."""
    if not raw:
        return ""
    source = str(raw)
    looks_like_html = HTML_TAG_RE.search(source) is not None
    cleaned = ""
    if looks_like_html:
        # Short RSS snippets are handled faster and more faithfully by the stdlib fallback;
        # trafilatura is used for substantial HTML article bodies.
        extracted = _trafilatura_extract(source) if len(source) >= 400 else None
        if extracted and extracted.strip():
            cleaned = extracted
        else:
            parser = _FallbackHTMLText()
            try:
                parser.feed(source)
                parser.close()
            except Exception:
                cleaned = html.unescape(HTML_TAG_RE.sub(" ", source))
            else:
                cleaned = parser.text()
    else:
        cleaned = html.unescape(source)
    cleaned = normalize_whitespace(cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
    return cleaned


def canonicalize_url(url: str | None) -> str | None:
    """Canonical http(s) URL without fragment and tracking parameters, or None."""
    if not url:
        return None
    candidate = url.strip()
    if not candidate:
        return None
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    try:
        port = parts.port
    except ValueError:
        return None
    netloc = host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"

    path = unicodedata.normalize("NFC", parts.path or "/")
    if path != "/":
        path = path.rstrip("/") or "/"

    kept_query: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered.startswith("utm_") or lowered in TRACKING_QUERY_KEYS:
            continue
        kept_query.append((key, value))
    kept_query.sort()
    query = urlencode(kept_query, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def detect_language(text: str) -> str:
    """Lightweight script-ratio language hint: en / ru / other / unknown."""
    cyrillic = len(CYRILLIC_RE.findall(text))
    latin = len(LATIN_RE.findall(text))
    total = cyrillic + latin
    if total < 4:
        return "unknown"
    if cyrillic / total >= 0.30:
        return "ru"
    if latin / total >= 0.70:
        return "en"
    return "other"


def load_stopwords(path: Path) -> frozenset[str]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot load stopwords {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Stopwords file {path} must be a mapping")
    words: set[str] = set()
    for language in ("en", "ru"):
        values = raw.get(language, [])
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ConfigError(f"Stopwords {path}: {language!r} must be a list of strings")
        words.update(value.casefold() for value in values)
    return frozenset(words)


def stem_token(token: str) -> str:
    """Conservative deterministic stemmer for English and Russian surface forms."""
    if token.isascii() and token.isalpha() and len(token) > 4:
        base = token
        if token.endswith("ies") and len(token) > 4:
            base = token[:-3] + "y"
        elif token.endswith("ing") and len(token) - 3 >= 3:
            base = token[:-3]
        elif token.endswith("ed") and len(token) - 2 >= 3:
            base = token[:-2]
        elif token.endswith("s") and not token.endswith(("ss", "us", "is")):
            base = token[:-1]
        if len(base) > 5 and base.endswith("e"):
            base = base[:-1]
        return base
    if not token.isascii() and token.isalpha() and len(token) > 4:
        for ending in _RU_ENDINGS:
            if token.endswith(ending) and len(token) - len(ending) >= 4:
                return token[: -len(ending)]
    return token


def tokenize(text: str, stopwords: Iterable[str]) -> tuple[str, ...]:
    """Lowercase, Unicode word tokenization with stopword removal and stemming."""
    stops = stopwords if isinstance(stopwords, frozenset) else frozenset(stopwords)
    tokens: list[str] = []
    for match in TOKEN_RE.finditer(unicodedata.normalize("NFKC", text).casefold()):
        raw = match.group(0)
        if len(raw) < 2 or raw in stops:
            continue
        stemmed = stem_token(raw)
        if len(stemmed) >= 2:
            tokens.append(stemmed)
    return tuple(tokens)


def keyword_tokens(term: str, stopwords: Iterable[str]) -> tuple[str, ...]:
    """Tokenize a taxonomy term (used for both keywords and aliases)."""
    return tokenize(term, stopwords)


def title_shingles(title_tokens: Iterable[str]) -> frozenset[str]:
    tokens = tuple(title_tokens)
    if not tokens:
        return frozenset()
    text = " ".join(tokens)
    if len(text) < 5:
        return frozenset({text})
    return frozenset(text[index : index + 5] for index in range(len(text) - 4))


def body_shingles(tokens: Iterable[str]) -> frozenset[str]:
    values = tuple(tokens)
    if not values:
        return frozenset()
    if len(values) < 3:
        return frozenset(values)
    return frozenset(
        f"{values[index]} {values[index + 1]} {values[index + 2]}"
        for index in range(len(values) - 2)
    )


def jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    intersection = len(left & right)
    if intersection == 0:
        return 0.0
    union = len(left | right)
    return intersection / union


def mixed_similarity(
    *,
    left_title: frozenset[str],
    left_body: frozenset[str],
    right_title: frozenset[str],
    right_body: frozenset[str],
) -> float:
    """Combined title/body Jaccard similarity (0..1)."""
    title_sim = jaccard(left_title, right_title)
    body_sim = jaccard(left_body, right_body)
    if left_title and right_title and left_body and right_body:
        return 0.5 * title_sim + 0.5 * body_sim
    if left_title and right_title:
        return title_sim
    return body_sim


def value_from_yaml(path: Path) -> Any:
    """Small helper used by tests/taxonomy to read YAML."""
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot read YAML {path}: {exc}") from exc
