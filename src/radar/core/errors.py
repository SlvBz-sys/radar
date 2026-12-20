"""Core error hierarchy. Extended in later milestones (jobs, vault, adapters)."""


class RadarError(Exception):
    """Base class for all Radar errors."""


class ConfigError(RadarError):
    """Invalid or unreadable configuration."""


class DatabaseError(RadarError):
    """SQLite operation failed."""


class MigrationError(RadarError):
    """Schema migration failed."""
