"""Read-only parser for user-edited ``_stack-*.md`` notes in the vault."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from radar.core.errors import ConfigError

from .models import StackItem

ALLOWED_TRACKS = frozenset(
    {
        "releases",
        "eol",
        "regressions",
        "deprecations",
        "breaking",
        "patches",
        "pricing",
        "license",
    }
)
DEFAULT_TRACKS = ("releases", "eol", "regressions")
CONTOUR_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
FENCE_START_RE = re.compile(r"^```(?:ya?ml)\s*$", re.IGNORECASE)
FENCE_END_RE = re.compile(r"^```\s*$")


class _StackItemModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    version: str | None = None
    track: list[str] = Field(default_factory=lambda: list(DEFAULT_TRACKS))
    aliases: list[str] = Field(default_factory=list)
    eol_product: str | None = None
    enabled: bool = True

    @field_validator("name", mode="before")
    @classmethod
    def _name_text(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("item name must be a non-empty string")
        return value.strip()

    @field_validator("version", mode="before")
    @classmethod
    def _version_text(cls, value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("version must be a string or number")
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        raise ValueError("version must be a string or number")

    @field_validator("track")
    @classmethod
    def _validate_track(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for value in values:
            name = value.strip().lower()
            if name not in ALLOWED_TRACKS:
                raise ValueError(f"unknown track {value!r}")
            if name not in cleaned:
                cleaned.append(name)
        if not cleaned:
            raise ValueError("track must contain at least one value")
        return cleaned

    @field_validator("aliases")
    @classmethod
    def _validate_aliases(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("aliases must not be empty strings")
        return list(dict.fromkeys(value.strip() for value in values))

    @field_validator("eol_product")
    @classmethod
    def _validate_eol_product(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class _StackFileModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contour: str | None = None
    items: list[_StackItemModel]


@dataclass(frozen=True, slots=True)
class StackParseResult:
    items: tuple[StackItem, ...]
    errors: tuple[str, ...]
    files_found: int


def _extract_yaml_mapping(text: str, path: Path) -> dict[str, Any]:
    lines = text.splitlines()
    blocks: list[str] = []
    index = 0
    while index < len(lines):
        if FENCE_START_RE.fullmatch(lines[index].strip()):
            content: list[str] = []
            index += 1
            while index < len(lines) and not FENCE_END_RE.fullmatch(lines[index].strip()):
                content.append(lines[index])
                index += 1
            if index >= len(lines):
                raise ConfigError(f"Stack note {path}: YAML code block is not closed")
            blocks.append("\n".join(content))
        index += 1

    yaml_errors: list[str] = []
    candidates: list[str] = blocks
    if not candidates:
        candidates = [text]
    for block_index, block in enumerate(candidates):
        if not block.strip():
            continue
        try:
            parsed: object = yaml.safe_load(block)
        except yaml.YAMLError as exc:
            if block_index == 0 and len(candidates) == 1:
                raise ConfigError(f"Invalid YAML in stack note {path}: {exc}") from exc
            yaml_errors.append(f"invalid YAML block: {exc}")
            continue
        if isinstance(parsed, dict) and "items" in parsed:
            return parsed
    if yaml_errors:
        raise ConfigError(f"Stack note {path}: {'; '.join(yaml_errors)}")
    raise ConfigError(f"Stack note {path}: no YAML mapping with an 'items' list found")


def _slugify(name: str) -> str:
    normalized = unicodedata.normalize("NFKC", name).casefold()
    slug = re.sub(r"[\W_]+", "-", normalized, flags=re.UNICODE).strip("-")
    if slug:
        return slug[:80]
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]


def _contour_for_file(filename: str) -> str:
    stem = Path(filename).stem
    suffix = stem[len("_stack-") :] if stem.startswith("_stack-") else stem.lstrip("_")
    mapping = {"windows": "windows-corp"}
    contour = mapping.get(suffix, suffix)
    if CONTOUR_RE.fullmatch(contour) is None:
        raise ConfigError(f"Cannot derive contour from stack file name: {filename!r}")
    return contour


def parse_stack_note(path: Path, filename: str) -> tuple[StackItem, ...]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read stack note {path}: {exc}") from exc
    if not text.strip():
        raise ConfigError(f"Stack note {path} is empty")

    raw = _extract_yaml_mapping(text, path)
    try:
        parsed = _StackFileModel.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid stack note {path}: {exc}") from exc

    contour = parsed.contour.strip().lower() if parsed.contour else _contour_for_file(filename)
    if contour == "windows":
        contour = "windows-corp"
    if CONTOUR_RE.fullmatch(contour) is None:
        raise ConfigError(f"Stack note {path}: invalid contour {contour!r}")

    items: list[StackItem] = []
    seen_keys: set[str] = set()
    for entry in parsed.items:
        if not entry.enabled:
            continue
        item_key = f"{contour}:{_slugify(entry.name)}"
        if item_key in seen_keys:
            raise ConfigError(f"Stack note {path}: duplicate item {entry.name!r}")
        seen_keys.add(item_key)
        items.append(
            StackItem(
                item_key=item_key,
                contour=contour,
                name=entry.name,
                version=entry.version,
                track=tuple(entry.track),
                aliases=tuple(entry.aliases),
                eol_product=entry.eol_product,
                source_file=filename,
            )
        )
    return tuple(items)


def parse_stack_files(vault_root: Path, file_names: Sequence[str]) -> StackParseResult:
    items: list[StackItem] = []
    errors: list[str] = []
    seen_keys: set[str] = set()
    files_found = 0
    for filename in file_names:
        path = vault_root / filename
        if not path.exists():
            continue
        files_found += 1
        if not path.is_file():
            errors.append(f"{filename}: not a regular file")
            continue
        try:
            parsed_items = parse_stack_note(path, filename)
        except ConfigError as exc:
            errors.append(str(exc))
            continue
        for item in parsed_items:
            if item.item_key in seen_keys:
                errors.append(f"{filename}: duplicate stack item key {item.item_key!r}")
                continue
            seen_keys.add(item.item_key)
            items.append(item)
    if errors:
        return StackParseResult(items=(), errors=tuple(errors), files_found=files_found)
    return StackParseResult(items=tuple(items), errors=(), files_found=files_found)
