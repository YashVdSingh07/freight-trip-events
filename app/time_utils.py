"""UTC/IST timestamp parsing, comparison, and formatting helpers."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

UTC = timezone.utc
IST = timezone(timedelta(hours=5, minutes=30))
EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
CLOCK_SKEW_SECONDS = 120

_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


class TimestampValidationError(ValueError):
    """Raised when a timestamp or date string cannot be parsed cleanly."""


def now_utc() -> datetime:
    """Return current UTC time truncated to whole seconds."""
    return datetime.now(UTC).replace(microsecond=0)


def parse_iso_datetime(value: object, field_name: str = "occurred_at") -> datetime:
    """Parse an ISO-8601 datetime with explicit timezone offset and convert to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise TimestampValidationError(
            f"{field_name} is required and must be a valid ISO-8601 timestamp with a timezone offset (for example, 2026-12-21T10:30:00+05:30 or 2026-12-21T05:00:00Z)."
        )

    raw = value.strip()
    if "T" not in raw and "t" not in raw and " " not in raw:
        raise TimestampValidationError(
            f"{field_name} must include both date and time with a timezone offset (for example, 2026-12-21T10:30:00+05:30)."
        )

    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise TimestampValidationError(
            f"{field_name} is not a valid ISO-8601 timestamp. Provide a value like 2026-12-21T10:30:00+05:30 or 2026-12-21T05:00:00Z."
        ) from exc

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise TimestampValidationError(
            f"{field_name} must include a timezone offset such as Z or +05:30 so the time can be stored accurately in UTC."
        )

    return dt.astimezone(UTC)


def parse_iso_date(value: object, field_name: str = "delivery_date") -> str:
    """Validate and return a strict YYYY-MM-DD calendar date string."""
    if not isinstance(value, str) or not value.strip():
        raise TimestampValidationError(
            f"{field_name} is required and must be a date in YYYY-MM-DD format."
        )

    raw = value.strip()
    if len(raw) != 10:
        raise TimestampValidationError(
            f"{field_name} must be in YYYY-MM-DD format (for example, 2026-12-28)."
        )

    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise TimestampValidationError(
            f"{field_name} is not a valid calendar date. Use YYYY-MM-DD format."
        ) from exc

    return parsed.isoformat()


def to_epoch_us(dt: datetime) -> int:
    """Convert an aware datetime to exact integer microseconds since Unix epoch."""
    delta = dt.astimezone(UTC) - EPOCH_UTC
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def format_utc(dt: datetime) -> str:
    """Format a datetime as canonical UTC ISO-8601 ending in Z."""
    utc_dt = dt.astimezone(UTC)
    if utc_dt.microsecond == 0:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    fractional = f"{utc_dt.microsecond:06d}".rstrip("0")
    return f"{utc_dt.strftime('%Y-%m-%dT%H:%M:%S')}.{fractional}Z"


def format_ist_csv(utc_iso: str) -> str:
    """Format a stored UTC ISO-8601 timestamp as IST 12-hour AM/PM for CSV export."""
    dt = parse_iso_datetime(utc_iso, field_name="timestamp").astimezone(IST)
    month_abbr = _MONTHS[dt.month - 1]
    hour_12 = dt.hour % 12 or 12
    meridiem = "AM" if dt.hour < 12 else "PM"
    return f"{dt.day:02d} {month_abbr} {dt.year}, {hour_12:02d}:{dt.minute:02d} {meridiem} IST"
