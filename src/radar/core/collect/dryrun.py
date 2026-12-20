"""Dry-run source testing: fetch and parse without writing raw_items or source state."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from radar.core.collect.registry import AdapterRegistry, build_default_adapters
from radar.core.contracts import FetchState, HttpClient, SourceRef
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.repositories.raw_items import RawItemsRepo
from radar.core.repositories.sources import SourcesRepo


@dataclass(frozen=True, slots=True)
class SourceTestResult:
    source_id: str
    not_modified: bool
    entries_count: int
    sample: tuple[tuple[str | None, str | None], ...]


async def dry_run_source(
    *,
    db: Database,
    source_id: str,
    http: HttpClient,
    adapters: AdapterRegistry | None = None,
    sample_size: int = 5,
) -> SourceTestResult:
    source = SourcesRepo(db).get(source_id)
    if source is None:
        raise ConfigError(f"Source not found: {source_id}")
    registry = adapters if adapters is not None else build_default_adapters()
    adapter = registry.get(source.adapter)
    if adapter is None:
        raise ConfigError(f"Unknown adapter {source.adapter!r} for source {source_id!r}")

    known = RawItemsRepo(db).known_external_ids(source.id)
    state = FetchState(
        etag=source.etag,
        last_modified=source.last_modified,
        cursor=dict(source.cursor),
        known_external_ids=known,
    )
    ref = SourceRef(id=source.id, endpoint=source.endpoint, options=dict(source.options))
    result = await adapter.fetch(ref, state, http)
    sample: Sequence[tuple[str | None, str | None]] = tuple(
        (entry.title, entry.url) for entry in result.entries[:sample_size]
    )
    return SourceTestResult(
        source_id=source.id,
        not_modified=result.not_modified,
        entries_count=len(result.entries),
        sample=tuple(sample),
    )
