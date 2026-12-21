"""Typed records for deep requests, evidence and research output."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class DeepRequest:
    id: int
    source: str
    source_ref: str
    question: str
    context: dict[str, object]
    level: str
    status: str
    result_path: str | None
    error: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    id: str
    kind: str
    title: str
    url: str | None
    source: str
    published_at: datetime | None
    excerpt: str


@dataclass(frozen=True, slots=True)
class ResearchPlan:
    queries: tuple[str, ...]
    subquestions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeepClaim:
    id: int
    text: str
    evidence_ids: tuple[str, ...]
    kind: str
    supported: bool | None = None
    comment: str | None = None


@dataclass(frozen=True, slots=True)
class DeepSection:
    heading: str
    body: str


@dataclass(frozen=True, slots=True)
class DeepBrief:
    title: str
    summary: str
    sections: tuple[DeepSection, ...]
    claims: tuple[DeepClaim, ...]
    open_questions: tuple[str, ...]
    confidence: str
    verifier_notes: str = ""
    verification_failed: bool = False
    evidence: tuple[EvidenceItem, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class DeepRunResult:
    request_id: int
    note_path: str
    title: str
    confidence: str
    evidence_count: int
    claim_count: int
    unsupported_claims: int
    estimated_cost_usd: float
