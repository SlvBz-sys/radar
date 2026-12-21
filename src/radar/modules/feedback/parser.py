"""Read-only parser of reaction tags placed on lines of daily brief notes."""

from __future__ import annotations

import hashlib
import re

from .models import BriefItemLog, DetectedReaction

REACTION_TAG_RE = re.compile(r"#radar/(up|noise|follow)\b", re.IGNORECASE)
INLINE_CODE_RE = re.compile(r"`[^`]*`")
TASK_LINE_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
CHECKBOX_REACTIONS = (
    ("up", ("👍", "полезно")),
    ("noise", ("🔇", "шум")),
    ("follow", ("👀", "следить")),
)


def item_ref_for(item: BriefItemLog) -> str:
    if item.story_key:
        return item.story_key
    if item.url:
        return "url:" + hashlib.sha256(item.url.encode("utf-8")).hexdigest()[:32]
    return "title:" + hashlib.sha256(item.title.encode("utf-8")).hexdigest()[:32]


def _match_item(line: str, items: list[BriefItemLog]) -> BriefItemLog | None:
    plain_line = line.replace("\\", "")
    for item in items:
        if item.url and (item.url in line or item.url.replace(" ", "%20") in line):
            return item
        if item.title and item.title in plain_line:
            return item
    return None


def _checkbox_reaction(line: str) -> str | None:
    """Map a checked feedback checkbox (``- [x] 👍 полезно``) to a reaction tag."""
    match = TASK_LINE_RE.match(line)
    if match is None or match.group(1) not in ("x", "X"):
        return None
    label = match.group(2).casefold()
    for tag, markers in CHECKBOX_REACTIONS:
        if any(marker in label for marker in markers):
            return tag
    return None


def parse_note_reactions(
    note_path: str,
    text: str,
    items: list[BriefItemLog],
) -> list[DetectedReaction]:
    """Pair inline #radar/* tags with the brief item they annotate.

    Notes are never modified. Tags inside inline code are ignored, and a tag only attaches to
    an item when the current line itself or a directly preceding item line is recognized.
    """
    if not items:
        return []
    reactions: list[DetectedReaction] = []
    seen: set[tuple[str, str]] = set()
    current: BriefItemLog | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            current = None
            continue
        matched = _match_item(line, items)
        if matched is not None:
            current = matched
        if current is None:
            continue
        visible = INLINE_CODE_RE.sub("", line)
        tags = [match.casefold() for match in REACTION_TAG_RE.findall(visible)]
        checkbox_tag = _checkbox_reaction(visible)
        if checkbox_tag is not None:
            tags.append(checkbox_tag)
        tags = list(dict.fromkeys(tags))
        item_ref = item_ref_for(current)
        for tag in tags:
            key = (item_ref, tag)
            if key in seen:
                continue
            seen.add(key)
            reactions.append(
                DetectedReaction(
                    note_path=note_path,
                    item_ref=item_ref,
                    tag=tag,
                    kind=tag,
                    story_key=current.story_key,
                    story_id=current.story_id,
                    title=current.title,
                    url=current.url,
                    source_id=current.source_id,
                    topic_id=current.topic_id,
                    contour=current.contour,
                )
            )
    return reactions
