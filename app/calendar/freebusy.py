"""Free/Busy: colleagues' busy intervals and nothing else (docs/AGENTS.md §24.4).

The result type has no room for titles, descriptions, links, attendees or the
kind of event, so a private Google entry can only ever show up as "busy".
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import NotFoundError, ValidationError
from app.calendar.models import CalendarEvent, CalendarEventAttendee
from app.infrastructure.config import get_settings
from app.users.models import User

Interval = tuple[datetime, datetime]


def merge_intervals(intervals: list[Interval], start: datetime, end: datetime) -> list[Interval]:
    """Clip to the window and join overlapping or touching intervals."""
    clipped = sorted(
        (max(s, start), min(e, end)) for s, e in intervals if s < end and e > start
    )
    merged: list[Interval] = []
    for s, e in clipped:
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


async def get_free_busy(
    session: AsyncSession,
    *,
    caller: User,
    user_ids: list[uuid.UUID],
    start_at: datetime,
    end_at: datetime,
) -> dict[uuid.UUID, list[Interval]]:
    settings = get_settings()
    start, end = start_at.astimezone(UTC), end_at.astimezone(UTC)
    if end <= start:
        raise ValidationError(
            "end_at must be after start_at", errors=[{"field": "end_at", "code": "INVALID_RANGE"}]
        )
    if (end - start).days > settings.calendar_free_busy_max_range_days:
        raise ValidationError(
            "Window is too wide",
            errors=[{"field": "end_at", "code": "RANGE_TOO_WIDE"}],
        )
    ids = list(dict.fromkeys(user_ids))
    if len(ids) > settings.calendar_free_busy_max_users:
        raise ValidationError(
            "Too many users", errors=[{"field": "user_ids", "code": "TOO_MANY_USERS"}]
        )

    known = set(
        (
            await session.execute(
                select(User.id).where(
                    User.organization_id == caller.organization_id, User.id.in_(ids)
                )
            )
        ).scalars()
    )
    if known != set(ids):
        # Other tenants' users are indistinguishable from nonexistent ones.
        raise NotFoundError("User not found")

    window = (
        CalendarEvent.organization_id == caller.organization_id,
        CalendarEvent.status == "confirmed",
        CalendarEvent.all_day.is_(False),
        CalendarEvent.start_at < end,
        CalendarEvent.end_at > start,
    )
    busy: dict[uuid.UUID, list[Interval]] = {user_id: [] for user_id in ids}

    # Everything in the person's own calendar (slots, own meetings, Google cache).
    owned = await session.execute(
        select(CalendarEvent.owner_id, CalendarEvent.start_at, CalendarEvent.end_at).where(
            *window, CalendarEvent.owner_id.in_(ids)
        )
    )
    for owner_id, s, e in owned:
        busy[owner_id].append((s, e))

    # Meetings someone else organizes, unless the person declined.
    invited = await session.execute(
        select(CalendarEventAttendee.user_id, CalendarEvent.start_at, CalendarEvent.end_at)
        .join(CalendarEvent, CalendarEvent.id == CalendarEventAttendee.event_id)
        .where(
            *window,
            CalendarEvent.type == "internal_meeting",
            CalendarEventAttendee.organization_id == caller.organization_id,
            CalendarEventAttendee.user_id.in_(ids),
            CalendarEventAttendee.rsvp_status != "declined",
        )
    )
    for user_id, s, e in invited:
        busy[user_id].append((s, e))

    return {user_id: merge_intervals(items, start, end) for user_id, items in busy.items()}
