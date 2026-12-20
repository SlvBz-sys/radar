from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from radar.core.errors import TemplateError
from radar.core.vault.templates import TemplateStore, build_environment

T0 = datetime(2026, 12, 20, 7, 0, 0, 123456, tzinfo=UTC)


def _extra_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "templates"
    directory.mkdir(exist_ok=True)
    return directory


def test_builtin_core_template_renders() -> None:
    store = TemplateStore()
    assert "core" in store.namespaces()
    rendered = store.render(
        "core:formatter_test.md.j2",
        {"title": "Radar test", "now": T0},
    )
    assert rendered.startswith("# Radar test\n")
    assert "2026-12-20T07:00:00.123456Z" in rendered
    assert "\r" not in rendered
    assert rendered.endswith("\n")


def test_filters_and_extra_namespace(tmp_path: Path) -> None:
    directory = _extra_dir(tmp_path)
    (directory / "filters.j2").write_text(
        "{{ 'Привет мир' | slug }}|"
        "{{ 3 | plural_ru('файл', 'файла', 'файлов') }}|"
        "{{ 'Note' | wikilink }}|"
        "{{ 'Note' | wikilink('подпись') }}|"
        "{{ '[[Already]]' | wikilink }}|"
        "{{ dt | utc }}|"
        "{{ nothing | utc }}",
        encoding="utf-8",
    )
    store = TemplateStore(extra_dirs={"test": directory})
    assert store.namespaces() == ("core", "test")
    rendered = store.render(
        "test:filters.j2",
        {"dt": T0, "nothing": None},
    )
    assert rendered == (
        "privet-mir|файла|[[Note]]|[[Note|подпись]]|[[Already]]|2026-12-20T07:00:00.123456Z|"
    )


def test_utc_filter_accepts_string() -> None:
    env = build_environment()
    assert env.filters["utc"]("already") == "already"


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        (0, "файлов"),
        (1, "файл"),
        (2, "файла"),
        (4, "файла"),
        (5, "файлов"),
        (11, "файлов"),
        (12, "файлов"),
        (14, "файлов"),
        (21, "файл"),
        (22, "файла"),
        (25, "файлов"),
        (101, "файл"),
        (111, "файлов"),
        (112, "файлов"),
        (-1, "файл"),
    ],
)
def test_plural_ru(number: int, expected: str) -> None:
    env = build_environment()
    assert env.filters["plural_ru"](number, "файл", "файла", "файлов") == expected


def test_newlines_are_normalized(tmp_path: Path) -> None:
    directory = _extra_dir(tmp_path)
    (directory / "crlf.j2").write_bytes(b"line1\r\nline2\rline3\n")
    store = TemplateStore(extra_dirs={"test": directory})
    assert store.render("test:crlf.j2", {}) == "line1\nline2\nline3\n"


def test_strict_undefined_raises_template_error(tmp_path: Path) -> None:
    directory = _extra_dir(tmp_path)
    (directory / "undef.j2").write_text("Hello {{ missing_name }}", encoding="utf-8")
    store = TemplateStore(extra_dirs={"test": directory})
    with pytest.raises(TemplateError, match="failed"):
        store.render("test:undef.j2", {})


def test_syntax_error_raises_template_error(tmp_path: Path) -> None:
    directory = _extra_dir(tmp_path)
    (directory / "bad.j2").write_text("{% if %}", encoding="utf-8")
    store = TemplateStore(extra_dirs={"test": directory})
    with pytest.raises(TemplateError, match="failed"):
        store.render("test:bad.j2", {})


@pytest.mark.parametrize(
    "name",
    [
        "",
        "core",
        ":file.j2",
        "core:",
        "unknown:file.j2",
        "core:missing.j2",
        "core:../secret.j2",
        "core:/etc/passwd",
        "core:nested/ok.j2",
        "Bad:file.j2",
    ],
)
def test_bad_template_names_raise(tmp_path: Path, name: str) -> None:
    directory = _extra_dir(tmp_path)
    (directory / "secret.j2").write_text("secret", encoding="utf-8")
    store = TemplateStore(extra_dirs={"test": directory})
    with pytest.raises(TemplateError):
        store.render(name, {})


def test_extra_namespace_validation(tmp_path: Path) -> None:
    with pytest.raises(TemplateError, match="does not exist"):
        TemplateStore(extra_dirs={"test": tmp_path / "missing"})
    with pytest.raises(TemplateError, match="already registered"):
        TemplateStore(extra_dirs={"core": _extra_dir(tmp_path)})
    with pytest.raises(TemplateError, match="Invalid template namespace"):
        TemplateStore(extra_dirs={"Bad": _extra_dir(tmp_path)})


def test_nested_template_path_inside_namespace(tmp_path: Path) -> None:
    directory = _extra_dir(tmp_path)
    (directory / "sub").mkdir()
    (directory / "sub" / "nested.j2").write_text("nested ok", encoding="utf-8")
    store = TemplateStore(extra_dirs={"test": directory})
    assert store.render("test:sub/nested.j2", {}) == "nested ok"
