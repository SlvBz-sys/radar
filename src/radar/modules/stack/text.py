"""Small text/version helpers for deterministic stack matching."""

from __future__ import annotations

import html
import re
import unicodedata
from datetime import date

HTML_TAG_RE = re.compile(r"<[^>]+>")
TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
VERSION_RE = re.compile(r"(?<![0-9a-z.])v?(\d+\.\d+(?:\.\d+)?)(?![0-9a-z.])")
NUMERIC_VERSION_RE = re.compile(r"^[vV]?(\d+(?:\.\d+){0,3})")


def strip_html(text: str) -> str:
    unescaped = html.unescape(text)
    without_tags = HTML_TAG_RE.sub(" ", unescaped)
    return unicodedata.normalize("NFKC", without_tags)


def tokenize(text: str) -> tuple[str, ...]:
    return tuple(TOKEN_RE.findall(strip_html(text).casefold()))


def phrase_tokens(phrase: str) -> tuple[str, ...]:
    return tokenize(phrase)


def ngram_sets(tokens: tuple[str, ...], max_n: int) -> dict[int, set[tuple[str, ...]]]:
    result: dict[int, set[tuple[str, ...]]] = {}
    for size in range(1, max(1, max_n) + 1):
        if len(tokens) < size:
            result[size] = set()
        else:
            result[size] = {tokens[index : index + size] for index in range(len(tokens) - size + 1)}
    return result


def contains_phrases(
    tokens: tuple[str, ...],
    phrases: tuple[tuple[str, ...], ...],
    ngrams: dict[int, set[tuple[str, ...]]] | None = None,
    *,
    max_n: int | None = None,
) -> bool:
    if not phrases:
        return False
    needed_max = max_n or max(len(phrase) for phrase in phrases)
    sets = ngrams if ngrams is not None else ngram_sets(tokens, needed_max)
    return any(phrase in sets.get(len(phrase), set()) for phrase in phrases)


def parse_numeric_version(value: str) -> tuple[int, ...] | None:
    match = NUMERIC_VERSION_RE.match(value.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def compare_versions(candidate: str, installed: str) -> int | None:
    left = parse_numeric_version(candidate)
    right = parse_numeric_version(installed)
    if left is None or right is None:
        return None
    size = max(len(left), len(right))
    left_padded = left + (0,) * (size - len(left))
    right_padded = right + (0,) * (size - len(right))
    if left_padded > right_padded:
        return 1
    if left_padded < right_padded:
        return -1
    return 0


def parse_iso_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None
