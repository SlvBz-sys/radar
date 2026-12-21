"""Shipped catalog of known products, aliases, source hints and EOL slugs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from radar.core.errors import ConfigError

from .text import phrase_tokens


class _ProductModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    name: str = Field(min_length=1)
    aliases: list[str] = Field(min_length=1)
    eol_product: str | None = None
    source_ids: list[str] = Field(default_factory=list)


class _CatalogFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    products: list[_ProductModel] = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    key: str
    name: str
    aliases: tuple[str, ...]
    eol_product: str | None
    source_ids: tuple[str, ...]
    phrase_tokens: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class Catalog:
    entries: tuple[CatalogEntry, ...]
    by_key: dict[str, CatalogEntry]
    by_source_id: dict[str, tuple[str, ...]]

    def resolve(self, name: str, own_aliases: tuple[str, ...]) -> CatalogEntry | None:
        name_tokens = phrase_tokens(name)
        own_alias_tokens = tuple(phrase_tokens(alias) for alias in own_aliases)
        best_entry: CatalogEntry | None = None
        best_score = 0
        for entry in self.entries:
            score = 0
            for alias_tokens in entry.phrase_tokens:
                if _contains_sequence(name_tokens, alias_tokens):
                    score = max(score, len(alias_tokens))
                for own_tokens in own_alias_tokens:
                    if own_tokens and (
                        own_tokens == alias_tokens
                        or _contains_sequence(own_tokens, alias_tokens)
                        or _contains_sequence(alias_tokens, own_tokens)
                    ):
                        score = max(score, min(len(own_tokens), len(alias_tokens)))
            if score > best_score:
                best_score = score
                best_entry = entry
        return best_entry


def _contains_sequence(tokens: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    if not needle or len(needle) > len(tokens):
        return False
    width = len(needle)
    return any(tokens[index : index + width] == needle for index in range(len(tokens) - width + 1))


def load_catalog(path: Path) -> Catalog:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot load stack catalog {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Stack catalog {path} must be a mapping")
    try:
        parsed = _CatalogFile.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid stack catalog {path}: {exc}") from exc

    entries: list[CatalogEntry] = []
    by_key: dict[str, CatalogEntry] = {}
    source_map: dict[str, list[str]] = {}
    for product in parsed.products:
        if product.key in by_key:
            raise ConfigError(f"Duplicate stack catalog product key: {product.key!r}")
        alias_phrases = tuple(
            dict.fromkeys(
                tokens
                for alias in (product.name, *product.aliases)
                if (tokens := phrase_tokens(alias))
            )
        )
        entry = CatalogEntry(
            key=product.key,
            name=product.name,
            aliases=tuple(product.aliases),
            eol_product=product.eol_product,
            source_ids=tuple(product.source_ids),
            phrase_tokens=alias_phrases,
        )
        entries.append(entry)
        by_key[entry.key] = entry
        for source_id in entry.source_ids:
            source_map.setdefault(source_id, []).append(entry.key)
    return Catalog(
        entries=tuple(entries),
        by_key=by_key,
        by_source_id={source_id: tuple(keys) for source_id, keys in source_map.items()},
    )
