"""Machine status note for deep requests."""

from __future__ import annotations

from datetime import datetime

from radar.core.contracts import JobContext
from radar.core.timeutil import format_utc

from .repository import DeepRepo

STATUS_NOTE_PATH = "_machine/deep.md"


def write_deep_status_note(
    ctx: JobContext,
    *,
    now: datetime,
    created_count: int = 0,
    note_errors: tuple[str, ...] = (),
) -> None:
    repo = DeepRepo(ctx.db)
    ctx.vault.write_machine_file(
        owner="module:deep",
        path=STATUS_NOTE_PATH,
        template="deep:status.md.j2",
        context={
            "generated_at": now,
            "counts": repo.status_counts(),
            "requests": repo.recent_requests(limit=20),
            "created_count": created_count,
            "note_errors": note_errors,
        },
        frontmatter={
            "type": "radar-deep-status",
            "generator": "deep",
            "owner": "module:deep",
            "generated_at": format_utc(now),
        },
    )
