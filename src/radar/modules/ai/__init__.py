"""AI module shell: owns AI-layer migrations; the runtime client lives in ``radar.ai``."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from radar.core.contracts import Module

PACKAGE_DIR = Path(__file__).resolve().parent


def build(config: Mapping[str, Any]) -> Module:
    """Register AI-layer schema migrations (no handlers or schedules)."""
    del config
    return Module(
        name="ai",
        migrations_dir=PACKAGE_DIR / "migrations",
    )


__all__ = ["build"]
