"""Checkbox reaction parser for samari lesson notes."""

from __future__ import annotations

import re

TASK_LINE_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
INLINE_CODE_RE = re.compile(r"`[^`]*`")

# Emoji markers are what the lesson template renders; exact text aliases are accepted too.
REACTION_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("knew", ("🟢", "уже знаю")),
    ("new", ("🆕", "новое")),
    ("hard", ("🔥", "сложно")),
    ("easy", ("🙂", "легко")),
)
EXACT_LABELS = {
    "уже знаю": "knew",
    "новое": "new",
    "сложно": "hard",
    "легко": "easy",
}


def parse_reactions(text: str) -> set[str]:
    """Return checked reaction keys from a lesson note; unchecked boxes are ignored."""
    found: set[str] = set()
    for line in text.splitlines():
        match = TASK_LINE_RE.match(line)
        if match is None or match.group(1) not in ("x", "X"):
            continue
        visible = INLINE_CODE_RE.sub("", match.group(2)).strip().casefold()
        if not visible:
            continue
        matched: str | None = None
        for reaction, markers in REACTION_MARKERS:
            if any(marker in visible for marker in markers):
                matched = reaction
                break
        if matched is None:
            matched = EXACT_LABELS.get(visible)
        if matched is not None:
            found.add(matched)
    return found
