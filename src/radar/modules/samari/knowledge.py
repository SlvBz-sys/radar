"""Knowledge map loader and validation for samari lessons."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from radar.core.errors import ConfigError

DEFAULT_KNOWLEDGE_PATH = Path(__file__).resolve().parent / "knowledge.yaml"


class _DomainModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    title: str = Field(min_length=1)


class _ConceptModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")
    domain: str
    title: str = Field(min_length=1)
    prereqs: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    difficulty: int = Field(default=1, ge=1, le=5)


class _KnowledgeFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    domains: list[_DomainModel] = Field(min_length=1)
    concepts: list[_ConceptModel] = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class ConceptDef:
    id: str
    domain: str
    domain_title: str
    title: str
    prereqs: tuple[str, ...]
    keywords: tuple[str, ...]
    difficulty: int


@dataclass(frozen=True, slots=True)
class KnowledgeMap:
    version: int
    domains: dict[str, str]
    concepts: tuple[ConceptDef, ...]
    by_id: dict[str, ConceptDef]

    def domain_order(self) -> tuple[str, ...]:
        return tuple(self.domains.keys())


def _check_cycle(by_id: dict[str, ConceptDef]) -> None:
    marks: dict[str, int] = {}

    def visit(concept_id: str, trail: tuple[str, ...]) -> None:
        mark = marks.get(concept_id, 0)
        if mark == 1:
            raise ConfigError(f"Cyclic concept prerequisites: {' -> '.join((*trail, concept_id))}")
        if mark == 2:
            return
        marks[concept_id] = 1
        for prereq in by_id[concept_id].prereqs:
            visit(prereq, (*trail, concept_id))
        marks[concept_id] = 2

    for concept_id in by_id:
        visit(concept_id, ())


def parse_knowledge(raw: object) -> KnowledgeMap:
    if not isinstance(raw, dict):
        raise ConfigError("Knowledge map must be a mapping")
    try:
        parsed = _KnowledgeFile.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid knowledge map: {exc}") from exc

    domains: dict[str, str] = {}
    for domain in parsed.domains:
        if domain.id in domains:
            raise ConfigError(f"Duplicate knowledge domain: {domain.id!r}")
        domains[domain.id] = domain.title

    concepts: list[ConceptDef] = []
    by_id: dict[str, ConceptDef] = {}
    for item in parsed.concepts:
        if item.id in by_id:
            raise ConfigError(f"Duplicate concept: {item.id!r}")
        if item.domain not in domains:
            raise ConfigError(f"Concept {item.id!r} references unknown domain {item.domain!r}")
        if item.id in item.prereqs:
            raise ConfigError(f"Concept {item.id!r} depends on itself")
        prereqs = tuple(dict.fromkeys(item.prereqs))
        keywords = tuple(
            dict.fromkeys(
                keyword.strip().casefold() for keyword in item.keywords if keyword.strip()
            )
        )
        concept = ConceptDef(
            id=item.id,
            domain=item.domain,
            domain_title=domains[item.domain],
            title=item.title,
            prereqs=prereqs,
            keywords=keywords,
            difficulty=item.difficulty,
        )
        concepts.append(concept)
        by_id[concept.id] = concept

    for concept in concepts:
        for prereq in concept.prereqs:
            if prereq not in by_id:
                raise ConfigError(
                    f"Concept {concept.id!r} references unknown prerequisite {prereq!r}"
                )
    _check_cycle(by_id)
    return KnowledgeMap(
        version=parsed.version,
        domains=domains,
        concepts=tuple(concepts),
        by_id=by_id,
    )


def load_knowledge(path: Path | None = None) -> KnowledgeMap:
    knowledge_path = path if path is not None else DEFAULT_KNOWLEDGE_PATH
    try:
        raw = yaml.safe_load(knowledge_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot load knowledge map {knowledge_path}: {exc}") from exc
    return parse_knowledge(raw)
