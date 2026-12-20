"""Deterministic jitter helpers (no randomness: tests and restarts are reproducible)."""

from __future__ import annotations

import hashlib


def deterministic_jitter(key: str, max_seconds: int) -> int:
    """Return an integer in [0, max_seconds] derived from sha256(key)."""
    if max_seconds <= 0:
        return 0
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % (max_seconds + 1)
