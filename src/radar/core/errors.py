"""Core error hierarchy."""


class RadarError(Exception):
    """Base class for all Radar errors."""


class ConfigError(RadarError):
    """Invalid or unreadable configuration."""


class DatabaseError(RadarError):
    """SQLite operation failed."""


class MigrationError(RadarError):
    """Schema migration failed."""


class JobError(RadarError):
    """Base class for job execution errors."""


class RetryableJobError(JobError):
    """Transient handler failure: retry with exponential backoff."""


class PermanentJobError(JobError):
    """Permanent handler failure: move the job to dead without retries."""


class RetryLaterJobError(JobError):
    """Handler asks to retry after a specific delay (rate limits, maintenance)."""

    def __init__(self, delay_seconds: float, message: str = "") -> None:
        if delay_seconds < 0:
            raise ValueError("RetryLaterJobError delay_seconds must be non-negative")
        self.delay_seconds = float(delay_seconds)
        super().__init__(message or f"retry later in {self.delay_seconds:.1f}s")


class JobCancelled(JobError):
    """The job was cancelled by the user or stopped for a service shutdown."""
