"""Job handler for ``feedback.scan``: read reactions from brief notes and recompute weights."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict

from radar.core.contracts import JobContext
from radar.core.timeutil import format_utc

from .config import FeedbackConfig
from .parser import parse_note_reactions
from .repository import FeedbackRepo

BRIEF_NOTE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
STATUS_NOTE_PATH = "_machine/feedback.md"


class FeedbackPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def handle_feedback_scan(
    ctx: JobContext,
    payload: Any,
    *,
    config: FeedbackConfig,
) -> None:
    del payload
    now = ctx.clock.now()
    repo = FeedbackRepo(ctx.db)
    ctx.set_progress(percent=10, message="scanning brief notes")

    errors: list[str] = []
    scanned = 0
    if not repo.has_brief_items_table():
        errors.append("brief module tables are missing (enable brief and run db upgrade)")
    else:
        root = ctx.config.vault_root
        if root.is_dir():
            paths = sorted(
                path
                for path in root.iterdir()
                if path.is_file() and BRIEF_NOTE_RE.fullmatch(path.name)
            )
            for path in paths:
                try:
                    text = path.read_text(encoding="utf-8")
                except OSError as exc:
                    errors.append(f"{path.name}: {exc}")
                    continue
                items = repo.load_brief_items(path.name)
                reactions = parse_note_reactions(path.name, text, items)
                repo.replace_note_reactions(
                    note_path=path.name,
                    reactions=reactions,
                    now=now,
                )
                scanned += 1

    ctx.check_cancelled()
    ctx.set_progress(percent=70, message="recomputing topic/source weights")
    repo.recompute_weights(config, now=now)
    summary = repo.load_summary(
        notes_scanned=scanned,
        note_errors=tuple(errors),
    )

    if config.status_note:
        ctx.vault.write_machine_file(
            owner="module:feedback",
            path=STATUS_NOTE_PATH,
            template="feedback:status.md.j2",
            context={
                "generated_at": now,
                "summary": summary,
                "up_weight": config.up_weight,
                "follow_weight": config.follow_weight,
                "noise_weight": config.noise_weight,
                "min_weight": config.min_weight,
                "max_weight": config.max_weight,
            },
            frontmatter={
                "type": "radar-feedback",
                "generator": "feedback",
                "owner": "module:feedback",
                "generated_at": format_utc(now),
            },
        )

    for error in errors:
        ctx.log.warning("feedback error: %s", error, extra={"event": "feedback_error"})
    ctx.log.info(
        "feedback scan complete: notes=%d reactions=%d up=%d noise=%d follow=%d",
        summary.notes_scanned,
        summary.reactions_total,
        summary.up_total,
        summary.noise_total,
        summary.follow_total,
        extra={
            "event": "feedback_scanned",
            "feedback_notes": summary.notes_scanned,
            "feedback_reactions": summary.reactions_total,
            "feedback_up": summary.up_total,
            "feedback_noise": summary.noise_total,
            "feedback_follow": summary.follow_total,
        },
    )
    ctx.set_progress(percent=100, message="feedback scan complete")
