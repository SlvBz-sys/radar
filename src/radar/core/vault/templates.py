"""Jinja2 template store with namespace prefixes and deterministic Markdown filters."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, StrictUndefined
from jinja2 import TemplateError as JinjaTemplateError

from radar.core.errors import TemplateError, VaultPathError
from radar.core.timeutil import format_utc
from radar.core.vault.paths import slugify, validate_namespace, validate_relative_path

CORE_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def _filter_utc(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return format_utc(value)
    return str(value)


def _filter_slug(value: Any) -> str:
    return slugify(str(value))


def _filter_wikilink(target: Any, label: Any | None = None) -> str:
    text = str(target).strip()
    if text.startswith("[[") and text.endswith("]]"):
        text = text[2:-2]
    if label is not None and str(label).strip():
        return f"[[{text}|{label}]]"
    return f"[[{text}]]"


def _filter_plural_ru(value: Any, one: str, few: str, many: str) -> str:
    number = abs(int(value))
    last_two = number % 100
    last_one = number % 10
    if 11 <= last_two <= 14:
        return many
    if last_one == 1:
        return one
    if 2 <= last_one <= 4:
        return few
    return many


def _filter_is_finite(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return True


def build_environment() -> Environment:
    env = Environment(
        undefined=StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["utc"] = _filter_utc
    env.filters["slug"] = _filter_slug
    env.filters["wikilink"] = _filter_wikilink
    env.filters["plural_ru"] = _filter_plural_ru
    env.filters["is_finite"] = _filter_is_finite
    return env


class TemplateStore:
    """Resolves ``namespace:relative/name.j2`` templates inside configured directories."""

    def __init__(self, *, extra_dirs: Mapping[str, Path] | None = None) -> None:
        self._env = build_environment()
        self._dirs: dict[str, Path] = {"core": CORE_TEMPLATES_DIR.resolve()}
        for namespace, directory in (extra_dirs or {}).items():
            try:
                validate_namespace(namespace)
            except VaultPathError as exc:
                raise TemplateError(str(exc)) from exc
            if namespace in self._dirs:
                raise TemplateError(f"Template namespace {namespace!r} is already registered")
            resolved = directory.resolve()
            if not resolved.is_dir():
                raise TemplateError(f"Template directory does not exist: {directory}")
            self._dirs[namespace] = resolved

    def namespaces(self) -> tuple[str, ...]:
        return tuple(sorted(self._dirs))

    def _resolve(self, template_name: str) -> Path:
        namespace, separator, relative_name = template_name.partition(":")
        if not separator or not namespace or not relative_name:
            raise TemplateError(f"Template name must be 'namespace:file', got {template_name!r}")
        directory = self._dirs.get(namespace)
        if directory is None:
            raise TemplateError(f"Unknown template namespace: {namespace!r}")
        try:
            segments = validate_relative_path(relative_name)
        except VaultPathError as exc:
            raise TemplateError(f"Invalid template path {template_name!r}: {exc}") from exc
        candidate = directory.joinpath(*segments)
        resolved = candidate.resolve()
        if not resolved.is_relative_to(directory):
            raise TemplateError(f"Template path escapes namespace directory: {template_name!r}")
        if not resolved.is_file():
            raise TemplateError(f"Template not found: {template_name!r}")
        return resolved

    def render(self, template_name: str, context: Mapping[str, Any]) -> str:
        path = self._resolve(template_name)
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise TemplateError(f"Cannot read template {template_name!r}: {exc}") from exc
        try:
            template = self._env.from_string(source)
            rendered = template.render(**dict(context))
        except JinjaTemplateError as exc:
            raise TemplateError(f"Template {template_name!r} failed: {exc}") from exc
        return rendered.replace("\r\n", "\n").replace("\r", "\n")
