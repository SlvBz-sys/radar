"""Vault path rules, transliteration slugs and deterministic helpers."""

from __future__ import annotations

import re
import unicodedata

from radar.core.errors import VaultPathError

FORBIDDEN_FILENAME_CHARS = frozenset('\\:*?"<>|')
MAX_FILENAME_LENGTH = 120
OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

_CYRILLIC_TO_LATIN = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "yo",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "kh",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "shch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
}

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def validate_owner(owner: str) -> str:
    if OWNER_RE.fullmatch(owner) is None:
        raise VaultPathError(f"Invalid owner: {owner!r}")
    return owner


def validate_namespace(namespace: str) -> str:
    if NAMESPACE_RE.fullmatch(namespace) is None:
        raise VaultPathError(f"Invalid template namespace: {namespace!r}")
    return namespace


def validate_relative_path(path: str) -> tuple[str, ...]:
    """Validate and NFC-normalize a vault-relative POSIX path; return its segments."""
    if not isinstance(path, str) or not path:
        raise VaultPathError("Vault path must be a non-empty string")
    if "\x00" in path:
        raise VaultPathError("Vault path must not contain NUL bytes")

    normalized = unicodedata.normalize("NFC", path)
    if normalized.startswith("/") or normalized.endswith("/"):
        raise VaultPathError(f"Vault path must be relative and not end with '/': {path!r}")

    segments = normalized.split("/")
    for segment in segments:
        if not segment:
            raise VaultPathError(f"Vault path contains an empty segment: {path!r}")
        if segment in (".", ".."):
            raise VaultPathError(f"Vault path traversal is not allowed: {path!r}")
        if segment.startswith("."):
            raise VaultPathError(f"Vault path segment must not start with '.': {path!r}")
        if segment.endswith((" ", ".")):
            raise VaultPathError(f"Vault path segment must not end with space or '.': {path!r}")
        if len(segment) > MAX_FILENAME_LENGTH:
            raise VaultPathError(
                f"Vault path segment exceeds {MAX_FILENAME_LENGTH} characters: {path!r}"
            )
        if any(char in FORBIDDEN_FILENAME_CHARS for char in segment):
            raise VaultPathError(f"Vault path contains forbidden characters: {path!r}")
        if any(ord(char) < 32 or ord(char) == 127 for char in segment):
            raise VaultPathError(f"Vault path contains control characters: {path!r}")
    return tuple(segments)


def normalize_relative_path(path: str) -> str:
    return "/".join(validate_relative_path(path))


def slugify(text: str, *, max_length: int = MAX_FILENAME_LENGTH) -> str:
    """Deterministic ASCII slug with Cyrillic transliteration."""
    transliterated_chars: list[str] = []
    for char in text.lower():
        transliterated_chars.append(_CYRILLIC_TO_LATIN.get(char, char))
    transliterated = "".join(transliterated_chars)
    ascii_text = (
        unicodedata.normalize("NFKD", transliterated).encode("ascii", "ignore").decode("ascii")
    )
    slug = _SLUG_RE.sub("-", ascii_text.lower()).strip("-")
    if not slug:
        slug = "note"
    if len(slug) > max_length:
        slug = slug[:max_length].rstrip("-") or "note"
    return slug
