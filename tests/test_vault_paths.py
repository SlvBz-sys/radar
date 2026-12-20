from __future__ import annotations

import pytest

from radar.core.errors import VaultPathError
from radar.core.vault.paths import (
    normalize_relative_path,
    slugify,
    validate_namespace,
    validate_owner,
    validate_relative_path,
)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("note.md", ("note.md",)),
        ("notes/2026/note.md", ("notes", "2026", "note.md")),
        ("my note.md", ("my note.md",)),
        ("заметка.md", ("заметка.md",)),
        ("и\u0306.md", ("й.md",)),  # NFD -> NFC normalization
        ("_machine/status.md", ("_machine", "status.md")),
    ],
)
def test_validate_relative_path_valid(path: str, expected: tuple[str, ...]) -> None:
    assert validate_relative_path(path) == expected
    assert normalize_relative_path(path) == "/".join(expected)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/absolute.md",
        "dir/",
        "a//b.md",
        "../outside.md",
        "a/../b.md",
        "./a.md",
        "a/./b.md",
        ".hidden",
        "dir/.hidden",
        "trailing-space ",
        "dir/trailing-dot.",
        "a\\b.md",
        "a:b.md",
        "a*b.md",
        "a?b.md",
        'a"b.md',
        "a<b.md",
        "a>b.md",
        "a|b.md",
        "a/" + "x" * 121,
        "a/\x00b.md",
        "a/\nb.md",
        "a/\x7fb.md",
    ],
)
def test_validate_relative_path_invalid(path: str) -> None:
    with pytest.raises(VaultPathError):
        validate_relative_path(path)


def test_validate_relative_path_non_string() -> None:
    with pytest.raises(VaultPathError):
        validate_relative_path(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Привет, мир! Это тест", "privet-mir-eto-test"),
        ("Щука и ёж", "shchuka-i-yozh"),
        ("Hello, World!", "hello-world"),
        ("Café", "cafe"),
        ("2026-12-20", "2026-12-20"),
        ("___", "note"),
        ("", "note"),
        ("  Много   пробелов  ", "mnogo-probelov"),
        ("Объём — 100%", "obyom-100"),
    ],
)
def test_slugify(text: str, expected: str) -> None:
    assert slugify(text) == expected


def test_slugify_max_length_strips_trailing_hyphen() -> None:
    assert len(slugify("a" * 200)) == 120
    slug = slugify("abc " * 50, max_length=10)
    assert slug == "abc-abc-ab"
    assert len(slug) <= 10
    assert not slugify("abcd " * 10, max_length=5).endswith("-")
    assert slugify("abcd " * 10, max_length=5) == "abcd"


def test_validate_owner_and_namespace() -> None:
    assert validate_owner("core") == "core"
    assert validate_owner("module:brief") == "module:brief"
    for bad in ("", "Bad", "a b", "../x", "a/b", "a" * 65):
        with pytest.raises(VaultPathError):
            validate_owner(bad)
    assert validate_namespace("core") == "core"
    assert validate_namespace("processing.v2") == "processing.v2"
    for bad in ("", "Core", "a:b", "a b", "a/b", "a" * 65):
        with pytest.raises(VaultPathError):
            validate_namespace(bad)
