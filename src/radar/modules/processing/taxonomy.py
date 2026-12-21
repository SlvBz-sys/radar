"""Taxonomy loading and deterministic topic/entity/version extraction."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from radar.core.errors import ConfigError

from .models import ExtractedEntity, ExtractedTopic, ExtractedVersion
from .text import keyword_tokens

VERSION_RE = re.compile(r"(?<![0-9a-z.])v?(\d+\.\d+(?:\.\d+)?)(?![0-9a-z.])")
ALIAS_BOUNDARY_PREFIX = r"(?<![0-9a-z])"
ALIAS_BOUNDARY_SUFFIX = r"(?![0-9a-z])"
MAX_VERSION_DISTANCE = 80


class _ContourEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1)


class _TopicEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,63}$")
    label: str = Field(min_length=1)
    contour: str = Field(min_length=1)
    keywords: list[str] = Field(min_length=1)
    source_tags: list[str] = Field(default_factory=list)

    @field_validator("keywords", "source_tags")
    @classmethod
    def _no_empty_values(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("values must not be empty")
        return values


class _ProductEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    name: str = Field(min_length=1)
    kind: str = Field(default="product", min_length=1)
    aliases: list[str] = Field(min_length=1)
    source_ids: list[str] = Field(default_factory=list)

    @field_validator("aliases", "source_ids")
    @classmethod
    def _no_empty_values(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("values must not be empty")
        return values


class _TaxonomyFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    contours: dict[str, _ContourEntry]
    topics: list[_TopicEntry] = Field(min_length=1)
    products: list[_ProductEntry] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class KeywordTerm:
    display: str
    tokens: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TopicDef:
    id: str
    label: str
    contour: str
    terms: tuple[KeywordTerm, ...]
    source_tags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProductDef:
    key: str
    name: str
    kind: str
    terms: tuple[KeywordTerm, ...]
    aliases: tuple[str, ...]
    source_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Taxonomy:
    version: int
    contours: Mapping[str, str]
    topics: tuple[TopicDef, ...]
    products: tuple[ProductDef, ...]
    topic_by_id: Mapping[str, TopicDef]
    product_by_key: Mapping[str, ProductDef]
    source_product_hints: Mapping[str, tuple[str, ...]]
    max_term_length: int
    alias_patterns: tuple[tuple[re.Pattern[str], str], ...]


def _compile_terms(
    values: Iterable[str],
    stopwords: Iterable[str],
    *,
    label: str,
) -> tuple[KeywordTerm, ...]:
    result: list[KeywordTerm] = []
    seen: set[tuple[str, ...]] = set()
    for value in values:
        tokens = keyword_tokens(value, stopwords)
        if not tokens:
            raise ConfigError(f"Taxonomy {label}: term {value!r} has no searchable tokens")
        if tokens in seen:
            continue
        seen.add(tokens)
        result.append(KeywordTerm(display=value.casefold(), tokens=tokens))
    return tuple(result)


def _alias_pattern(alias: str) -> re.Pattern[str]:
    escaped = re.escape(alias.casefold().strip()).replace(r"\ ", r"[\s-]+")
    return re.compile(ALIAS_BOUNDARY_PREFIX + escaped + ALIAS_BOUNDARY_SUFFIX)


def load_taxonomy(path: Path, stopwords: Iterable[str]) -> Taxonomy:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot load taxonomy {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Taxonomy file {path} must be a mapping")
    try:
        parsed = _TaxonomyFile.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid taxonomy {path}: {exc}") from exc

    seen_topics: set[str] = set()
    topics: list[TopicDef] = []
    for topic_entry in parsed.topics:
        if topic_entry.id in seen_topics:
            raise ConfigError(f"Duplicate taxonomy topic id: {topic_entry.id!r}")
        seen_topics.add(topic_entry.id)
        if topic_entry.contour not in parsed.contours:
            raise ConfigError(
                f"Topic {topic_entry.id!r} references unknown contour {topic_entry.contour!r}"
            )
        terms = _compile_terms(topic_entry.keywords, stopwords, label=f"topic {topic_entry.id}")
        topics.append(
            TopicDef(
                id=topic_entry.id,
                label=topic_entry.label,
                contour=topic_entry.contour,
                terms=terms,
                source_tags=tuple(topic_entry.source_tags),
            )
        )

    seen_products: set[str] = set()
    products: list[ProductDef] = []
    hints: dict[str, list[str]] = {}
    alias_patterns: list[tuple[re.Pattern[str], str]] = []
    for product_entry in parsed.products:
        if product_entry.key in seen_products:
            raise ConfigError(f"Duplicate taxonomy product key: {product_entry.key!r}")
        seen_products.add(product_entry.key)
        terms = _compile_terms(
            product_entry.aliases, stopwords, label=f"product {product_entry.key}"
        )
        aliases = tuple(dict.fromkeys(alias.casefold().strip() for alias in product_entry.aliases))
        for alias in aliases:
            alias_patterns.append((_alias_pattern(alias), product_entry.key))
        for source_id in product_entry.source_ids:
            hints.setdefault(source_id, []).append(product_entry.key)
        products.append(
            ProductDef(
                key=product_entry.key,
                name=product_entry.name,
                kind=product_entry.kind,
                terms=terms,
                aliases=aliases,
                source_ids=tuple(product_entry.source_ids),
            )
        )

    # Prefer longer aliases first; stable on the remaining key for determinism.
    alias_patterns.sort(key=lambda item: (-len(item[0].pattern), item[1], item[0].pattern))

    max_term_length = 1
    for topic in topics:
        for term in topic.terms:
            max_term_length = max(max_term_length, len(term.tokens))
    for product in products:
        for term in product.terms:
            max_term_length = max(max_term_length, len(term.tokens))

    return Taxonomy(
        version=parsed.version,
        contours={key: entry.label for key, entry in parsed.contours.items()},
        topics=tuple(topics),
        products=tuple(products),
        topic_by_id={topic.id: topic for topic in topics},
        product_by_key={product.key: product for product in products},
        source_product_hints={source_id: tuple(keys) for source_id, keys in hints.items()},
        max_term_length=max_term_length,
        alias_patterns=tuple(alias_patterns),
    )


def _ngram_sets(tokens: tuple[str, ...], max_n: int) -> dict[int, set[tuple[str, ...]]]:
    ngrams: dict[int, set[tuple[str, ...]]] = {}
    for size in range(1, max(1, max_n) + 1):
        if len(tokens) < size:
            ngrams[size] = set()
        else:
            ngrams[size] = {tokens[index : index + size] for index in range(len(tokens) - size + 1)}
    return ngrams


def match_topics(
    tokens: tuple[str, ...],
    taxonomy: Taxonomy,
    source_tags: Iterable[str],
) -> tuple[ExtractedTopic, ...]:
    """Assign taxonomy topics from keyword terms and weak source-tag hints."""
    ngrams = _ngram_sets(tokens, taxonomy.max_term_length)
    tags = set(source_tags)
    result: list[ExtractedTopic] = []
    for topic in taxonomy.topics:
        matched_keywords = 0
        matched_terms: list[str] = []
        for term in topic.terms:
            if term.tokens in ngrams[len(term.tokens)]:
                matched_keywords += 1
                matched_terms.append(term.display)
        matched_tags: list[str] = []
        for tag in topic.source_tags:
            if tag in tags:
                matched_tags.append(f"source:{tag}")
        if matched_keywords == 0 and not matched_tags:
            continue
        if matched_keywords == 0:
            confidence = 0.25
        else:
            confidence = min(
                1.0,
                0.40 + 0.15 * (matched_keywords - 1) + 0.05 * min(len(matched_tags), 3),
            )
        result.append(
            ExtractedTopic(
                topic_id=topic.id,
                confidence=round(confidence, 3),
                matched_terms=tuple(matched_terms + matched_tags),
            )
        )
    return tuple(result)


def match_entities(
    tokens: tuple[str, ...],
    taxonomy: Taxonomy,
    source_id: str,
) -> tuple[ExtractedEntity, ...]:
    """Match product/technology aliases plus conservative source-id hints."""
    ngrams = _ngram_sets(tokens, max(1, taxonomy.max_term_length))
    found: dict[str, ExtractedEntity] = {}
    for product in taxonomy.products:
        matches = sum(1 for term in product.terms if term.tokens in ngrams[len(term.tokens)])
        if matches == 0:
            continue
        confidence = min(1.0, 0.50 + 0.15 * (matches - 1))
        found[product.key] = ExtractedEntity(
            entity_key=product.key,
            entity_type=product.kind,
            display_name=product.name,
            confidence=round(confidence, 3),
        )
    for product_key in taxonomy.source_product_hints.get(source_id, ()):
        if product_key in found:
            continue
        product = taxonomy.product_by_key[product_key]
        found[product_key] = ExtractedEntity(
            entity_key=product.key,
            entity_type=product.kind,
            display_name=product.name,
            confidence=0.35,
        )
    return tuple(found[key] for key in sorted(found))


def extract_versions(
    title: str,
    text: str,
    taxonomy: Taxonomy,
    entity_keys: Iterable[str],
) -> tuple[ExtractedVersion, ...]:
    """Extract dotted version tokens and map them to the nearest known product."""
    search_text = unicodedata.normalize("NFKC", f"{title}\n{text}").casefold()
    version_matches = list(VERSION_RE.finditer(search_text))
    if not version_matches:
        return ()

    positions: list[tuple[int, int, str]] = []
    for pattern, product_key in taxonomy.alias_patterns:
        for match in pattern.finditer(search_text):
            if match.end() > match.start():
                positions.append((match.start(), match.end(), product_key))
    if not positions:
        positions = []

    known_entities = tuple(entity_keys)
    result: dict[tuple[str, str], ExtractedVersion] = {}
    for version_match in version_matches:
        raw_version = version_match.group(1)
        if any(len(part) > 6 for part in raw_version.split(".")):
            continue
        distance: int | None = None
        chosen_key: str | None = None
        for pos_start, pos_end, product_key in positions:
            if pos_end <= version_match.start():
                gap = version_match.start() - pos_end
            elif pos_start >= version_match.end():
                gap = pos_start - version_match.end()
            else:
                gap = 0
            if gap > MAX_VERSION_DISTANCE:
                continue
            if (
                distance is None
                or gap < distance
                or (gap == distance and product_key < (chosen_key or ""))
            ):
                distance = gap
                chosen_key = product_key
        if chosen_key is None and len(known_entities) == 1:
            candidate = known_entities[0]
            if candidate in taxonomy.product_by_key:
                chosen_key = candidate
        if chosen_key is None or chosen_key not in taxonomy.product_by_key:
            continue
        product = taxonomy.product_by_key[chosen_key]
        key = (product.key, raw_version)
        result[key] = ExtractedVersion(
            product_key=product.key,
            product_name=product.name,
            version=raw_version,
        )
    return tuple(result[key] for key in sorted(result))
