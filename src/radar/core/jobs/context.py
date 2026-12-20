"""Concrete runtime JobContext handed to handlers."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from radar.core.clock import Clock
from radar.core.config import Settings
from radar.core.contracts import HttpClient, Vault
from radar.core.db import Database
from radar.core.errors import JobCancelled
from radar.core.repositories.jobs import JobsRepo


@dataclass(slots=True)
class RuntimeJobContext:
    job_id: int
    config: Settings
    clock: Clock
    db: Database
    http: HttpClient
    vault: Vault
    log: logging.Logger
    _cancel_event: asyncio.Event = field(init=False)
    _cancel_reason: str = field(default="cancelled", init=False)
    _jobs: JobsRepo = field(init=False)

    def __post_init__(self) -> None:
        self._cancel_event = asyncio.Event()
        self._jobs = JobsRepo(self.db)

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def cancel_reason(self) -> str:
        return self._cancel_reason

    def request_cancel(self, reason: str = "cancelled by user") -> None:
        """Signal cooperative cancellation (called by the worker)."""
        if not self._cancel_event.is_set():
            self._cancel_reason = reason
            self._cancel_event.set()

    def set_progress(self, percent: int | None = None, message: str | None = None) -> None:
        self._jobs.set_progress(
            self.job_id,
            percent=percent,
            message=message,
            now=self.clock.now(),
        )

    def check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise JobCancelled(self._cancel_reason)
