"""Time rules of the calendar: IANA zones, all-day dates and range arithmetic.

Instants are stored in UTC. An all-day event is a pair of local dates (end exclusive) and belongs to
those dates in any time zone: a deadline on 25 October is shown on the 25th to everybody.
"""

from datetime import UTC, date, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.errors import ValidationError

ONE_DAY = timedelta(days=1)


def zone(name: str, field: str = "timezone") -> ZoneInfo:
    """IANA zone by name ("Europe/Moscow"). Offsets like "+03:00" are not zones and are rejected."""
    try:
        if not name or "/" not in name and name != "UTC":
            raise ZoneInfoNotFoundError(name)
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValidationError.single(
            field, "INVALID_TIMEZONE", "timezone must be an IANA zone name, e.g. Europe/Moscow"
        ) from exc


def require_aware(value: datetime, field: str) -> datetime:
    """Datetimes must carry an offset: a naive value would silently be read as UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError.single(
            field, "TIMEZONE_REQUIRED", f"{field} must include a UTC offset, e.g. 2026-10-25T11:00:00+03:00"
        )
    return value


def all_day_bounds(start_date: date, end_date: date, tz: tzinfo) -> tuple[datetime, datetime]:
    """Instants covered by all-day dates [start_date, end_date) in the given zone, in UTC."""
    start = datetime(start_date.year, start_date.month, start_date.day, tzinfo=tz)
    end = datetime(end_date.year, end_date.month, end_date.day, tzinfo=tz)
    return start.astimezone(UTC), end.astimezone(UTC)


def local_dates(start: datetime, end: datetime, tz: tzinfo | None = None) -> tuple[date, date]:
    """Local dates touched by the range [start, end): (first, last exclusive).

    With `tz` both ends are read in that zone; without it each end keeps the offset it was sent with,
    so "2026-10-26T00:00:00+03:00" starts on 26 October, not on the 25th as its UTC form would.
    """
    first = (start.astimezone(tz) if tz else start).date()
    last_instant = end - timedelta(microseconds=1)
    last = (last_instant.astimezone(tz) if tz else last_instant).date()
    return first, last + ONE_DAY


def dates_overlap(start_date: date, end_date: date, first: date, last_exclusive: date) -> bool:
    return start_date < last_exclusive and end_date > first
