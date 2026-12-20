"""Asyncio worker pool with per-group concurrency, retries, progress and cancellation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import ValidationError

from radar.core.clock import Clock
from radar.core.config import Settings
from radar.core.contracts import HandlerSpec, HttpClient, JobContext, Vault
from radar.core.db import Database
from radar.core.errors import (
    ConfigError,
    JobCancelled,
    PermanentJobError,
    RetryableJobError,
    RetryLaterJobError,
)
from radar.core.jitter import deterministic_jitter
from radar.core.jobs.context import RuntimeJobContext
from radar.core.jobs.registry import HandlerRegistry
from radar.core.logging import bind_job_id, get_logger, reset_job_id
from radar.core.repositories.jobs import JobRow, JobsRepo


@dataclass(slots=True)
class _RunningJob:
    job: JobRow
    spec: HandlerSpec
    context: RuntimeJobContext
    task: asyncio.Task[None]
    group: str


class WorkerPool:
    def __init__(
        self,
        *,
        config: Settings,
        db: Database,
        clock: Clock,
        registry: HandlerRegistry,
        http: HttpClient,
        vault: Vault,
        poll_interval_seconds: float = 0.2,
        shutdown_grace_seconds: float = 30.0,
    ) -> None:
        self._config = config
        self._db = db
        self._clock = clock
        self._registry = registry
        self._http = http
        self._vault = vault
        self._poll_interval_seconds = poll_interval_seconds
        self._shutdown_grace_seconds = shutdown_grace_seconds
        self._worker_id = config.worker_id
        self._limits = config.concurrency.limits()
        self._jobs = JobsRepo(db)
        self._log = get_logger("worker")

        types_by_group: dict[str, list[str]] = {}
        for spec in registry.all():
            if spec.concurrency_group not in self._limits:
                raise ConfigError(
                    f"Handler {spec.type!r} uses unknown concurrency group "
                    f"{spec.concurrency_group!r}"
                )
            types_by_group.setdefault(spec.concurrency_group, []).append(spec.type)
        self._types_by_group: dict[str, tuple[str, ...]] = {
            group: tuple(types) for group, types in types_by_group.items()
        }
        self._running: dict[int, _RunningJob] = {}
        self._stop_requested = False
        self._stopping = False
        self._shutdown_started = False

    def request_stop(self) -> None:
        """Ask the main loop to stop claiming and perform a graceful shutdown."""
        self._stop_requested = True

    def _should_stop(self, stop_event: asyncio.Event | None) -> bool:
        return self._stop_requested or (stop_event is not None and stop_event.is_set())

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Run until stop is requested; recover own jobs first, then graceful shutdown."""
        self._stopping = False
        recovered = self._jobs.recover_worker_jobs(self._worker_id, now=self._clock.now())
        if recovered:
            self._log.info(
                "recovered %d job(s) for worker %s",
                recovered,
                self._worker_id,
                extra={"event": "jobs_recovered"},
            )

        try:
            while not self._should_stop(stop_event):
                try:
                    self._tick()
                except Exception as exc:
                    self._log.error(
                        "worker loop error: %r",
                        exc,
                        extra={"event": "worker_loop_error"},
                    )
                await asyncio.sleep(self._poll_interval_seconds)
        finally:
            await self._shutdown()

    def _tick(self) -> None:
        now = self._clock.now()
        self._jobs.reap_expired(now=now)
        self._poll_cancellations()
        self._claim_and_spawn(now)

    def _poll_cancellations(self) -> None:
        if not self._running:
            return
        requests = self._jobs.cancel_requests(self._worker_id)
        for job_id, reason in requests.items():
            running = self._running.get(job_id)
            if running is not None and not running.context.cancel_requested:
                running.context.request_cancel(reason)

    def _claim_and_spawn(self, now: datetime) -> None:
        for group, types in self._types_by_group.items():
            if not types:
                continue
            active = sum(1 for running in self._running.values() if running.group == group)
            free = self._limits[group] - active
            if free <= 0:
                continue
            timeouts = {
                type_name: self._registry.require(type_name).timeout_seconds for type_name in types
            }
            for _ in range(free):
                job = self._jobs.claim_next(
                    types=types,
                    timeouts=timeouts,
                    worker_id=self._worker_id,
                    now=now,
                )
                if job is None:
                    break
                spec = self._registry.get(job.type)
                if spec is None:
                    self._jobs.mark_dead(
                        job.id,
                        error=f"no handler registered for type {job.type!r}",
                        now=now,
                    )
                    continue
                ctx = RuntimeJobContext(
                    job_id=job.id,
                    config=self._config,
                    clock=self._clock,
                    db=self._db,
                    http=self._http,
                    vault=self._vault,
                    log=get_logger("jobs.handler"),
                )
                task = asyncio.create_task(
                    self._run_job(job, spec, ctx),
                    name=f"radar-job-{job.id}",
                )
                task.add_done_callback(self._on_task_done)
                self._running[job.id] = _RunningJob(
                    job=job,
                    spec=spec,
                    context=ctx,
                    task=task,
                    group=group,
                )

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._log.error(
                "job task crashed: %r",
                exc,
                extra={"event": "job_task_crashed"},
            )

    async def _run_job(self, job: JobRow, spec: HandlerSpec, ctx: RuntimeJobContext) -> None:
        job_ctx: JobContext = ctx
        token = bind_job_id(job.id)
        try:
            try:
                payload = spec.payload_model.model_validate_json(job.payload_json)
            except ValidationError as exc:
                if ctx.cancel_requested:
                    self._handle_job_cancelled(job, ctx, JobCancelled(ctx.cancel_reason))
                else:
                    self._jobs.mark_dead(
                        job.id,
                        error=f"invalid payload: {exc}",
                        now=self._clock.now(),
                    )
                return

            try:
                ctx.check_cancelled()
                await asyncio.wait_for(
                    spec.run(job_ctx, payload),
                    timeout=float(spec.timeout_seconds),
                )
            except JobCancelled as exc:
                self._handle_job_cancelled(job, ctx, exc)
            except TimeoutError:
                self._handle_retryable(job, spec, ctx, f"timeout after {spec.timeout_seconds}s")
            except RetryLaterJobError as exc:
                self._handle_retry_later(job, spec, ctx, exc)
            except RetryableJobError as exc:
                self._handle_retryable(job, spec, ctx, str(exc) or "retryable job error")
            except PermanentJobError as exc:
                self._handle_permanent(job, ctx, str(exc) or "permanent job error")
            except asyncio.CancelledError:
                self._requeue_interrupted(job)
                raise
            except Exception as exc:
                self._log.error(
                    "handler crashed: %r",
                    exc,
                    extra={"event": "job_handler_crashed"},
                )
                self._handle_retryable(job, spec, ctx, f"unexpected error: {exc!r}")
            else:
                self._jobs.mark_done(job.id, now=self._clock.now())
        finally:
            self._running.pop(job.id, None)
            reset_job_id(token)

    def _handle_job_cancelled(self, job: JobRow, ctx: RuntimeJobContext, exc: JobCancelled) -> None:
        now = self._clock.now()
        if self._stopping:
            self._jobs.requeue_interrupted(job.id, now=now)
        else:
            reason = ctx.cancel_reason if ctx.cancel_requested else (str(exc) or "cancelled")
            self._jobs.mark_cancelled(job.id, reason=reason, now=now)

    def _handle_permanent(self, job: JobRow, ctx: RuntimeJobContext, error: str) -> None:
        if ctx.cancel_requested:
            self._handle_job_cancelled(job, ctx, JobCancelled(ctx.cancel_reason))
            return
        self._jobs.mark_dead(job.id, error=error, now=self._clock.now())

    def _handle_retryable(
        self,
        job: JobRow,
        spec: HandlerSpec,
        ctx: RuntimeJobContext,
        error: str,
    ) -> None:
        if ctx.cancel_requested:
            self._handle_job_cancelled(job, ctx, JobCancelled(ctx.cancel_reason))
            return
        now = self._clock.now()
        if job.attempts >= job.max_attempts:
            self._jobs.mark_dead(job.id, error=error, now=now)
            return
        delay = self._backoff_seconds(spec, job.attempts, job.id)
        self._jobs.retry(
            job.id,
            run_after=now + timedelta(seconds=delay),
            error=error,
            now=now,
        )

    def _handle_retry_later(
        self,
        job: JobRow,
        spec: HandlerSpec,
        ctx: RuntimeJobContext,
        exc: RetryLaterJobError,
    ) -> None:
        del spec
        if ctx.cancel_requested:
            self._handle_job_cancelled(job, ctx, JobCancelled(ctx.cancel_reason))
            return
        now = self._clock.now()
        message = str(exc) or f"retry later in {exc.delay_seconds:.1f}s"
        if job.attempts >= job.max_attempts:
            self._jobs.mark_dead(job.id, error=message, now=now)
            return
        self._jobs.retry(
            job.id,
            run_after=now + timedelta(seconds=exc.delay_seconds),
            error=message,
            now=now,
        )

    def _backoff_seconds(self, spec: HandlerSpec, attempts: int, job_id: int) -> float:
        raw = min(
            spec.backoff_base_seconds * (2 ** max(0, attempts - 1)),
            spec.backoff_max_seconds,
        )
        jitter = deterministic_jitter(f"job:{job_id}:{attempts}", int(raw * 0.2)) if raw > 0 else 0
        return raw + float(jitter)

    def _requeue_interrupted(self, job: JobRow) -> None:
        try:
            self._jobs.requeue_interrupted(job.id, now=self._clock.now())
        except Exception as exc:
            self._log.error(
                "failed to requeue interrupted job %d: %r",
                job.id,
                exc,
                extra={"event": "job_requeue_failed"},
            )

    async def _shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self._stopping = True

        running = list(self._running.values())
        for item in running:
            item.context.request_cancel("service stopping")
        tasks = [item.task for item in running]
        if not tasks:
            return

        _done, pending = await asyncio.wait(tasks, timeout=self._shutdown_grace_seconds)
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
