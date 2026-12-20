"""Idempotent seeding of schedule definitions contributed by core or modules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from radar.core.contracts import ScheduleSpec
from radar.core.db import Database
from radar.core.errors import ConfigError
from radar.core.repositories.schedules import (
    ScheduleRow,
    SchedulesRepo,
    canonical_payload_json,
)
from radar.core.scheduler.cron import initial_next_run


@dataclass(frozen=True, slots=True)
class SeedReport:
    created: int = 0
    updated: int = 0
    unchanged: int = 0


def _definition_matches(
    existing: ScheduleRow,
    spec: ScheduleSpec,
    owner: str,
    payload_json: str,
) -> bool:
    return (
        existing.owner == owner
        and existing.job_type == spec.job_type
        and existing.payload_json == payload_json
        and existing.kind == spec.kind
        and existing.interval_seconds == spec.interval_seconds
        and existing.cron_expr == spec.cron
        and existing.timezone == spec.timezone
        and existing.misfire_policy == spec.misfire_policy
        and existing.grace_seconds == spec.grace_seconds
    )


def seed_schedules(
    db: Database,
    entries: Sequence[tuple[str, ScheduleSpec]],
    now: datetime,
) -> SeedReport:
    """Insert missing schedules; update changed definitions; preserve runtime state.

    Unchanged definitions keep ``enabled`` and ``next_run_at``. Changed definitions recompute
    ``next_run_at`` from ``now`` and also keep the existing ``enabled`` flag.
    """
    repo = SchedulesRepo(db)
    created = updated = unchanged = 0

    for owner, spec in entries:
        payload_json = canonical_payload_json(spec.payload)
        existing = repo.get(spec.id)
        if existing is None:
            repo.insert(
                spec=spec,
                owner=owner,
                next_run_at=initial_next_run(spec, now),
                now=now,
            )
            created += 1
            continue

        if existing.owner != owner:
            raise ConfigError(
                f"Schedule {spec.id!r} is already owned by {existing.owner!r}, not {owner!r}"
            )

        if _definition_matches(existing, spec, owner, payload_json):
            unchanged += 1
            continue

        repo.update_definition(
            spec.id,
            spec=spec,
            owner=owner,
            next_run_at=initial_next_run(spec, now),
            now=now,
        )
        updated += 1

    return SeedReport(created=created, updated=updated, unchanged=unchanged)
