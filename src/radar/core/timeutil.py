"""UTC time helpers.

Storage format is fixed-width UTC so that lexicographic order matches chronological order:
``YYYY-MM-DDTHH:MM:SS.ffffffZ``. Naive datetimes are rejected everywhere.
"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

UTC_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def now_utc() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def format_utc(dt: datetime) -> str:
    """Serialize an aware datetime as a fixed-width UTC string."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("format_utc() requires a timezone-aware datetime")
    return dt.astimezone(UTC).strftime(UTC_FORMAT)


def parse_utc(value: str) -> datetime:
    """Parse a fixed-width UTC string into an aware UTC datetime."""
    try:
        parsed = datetime.strptime(value, UTC_FORMAT)
    except ValueError as exc:
        raise ValueError(f"Invalid UTC timestamp: {value!r}") from exc
    return parsed.replace(tzinfo=UTC)


def localize(dt: datetime, tz: ZoneInfo) -> datetime:
    """Convert an aware datetime to the given timezone for display or scheduling."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("localize() requires a timezone-aware datetime")
    return dt.astimezone(tz)
