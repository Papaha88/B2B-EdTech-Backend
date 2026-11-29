"""Free/Busy: when colleagues are occupied, and nothing else about why.

What counts as busy:

- a confirmed meeting the person organizes or is invited to, unless they answered "declined"
  (no answer yet and "tentative" still occupy the time);
- their study slots;
- events of their Google calendar copy that are marked as occupying time;
- an all-day event occupies its whole local day(s) only if it is marked as occupying time.

Lesson deadlines, cancelled events and events marked "free" are not busy. Intervals of one person
are merged (overlapping and touching) and cut to the requested range, so the answer does not even
show how many events stand behind an interval.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.errors import ValidationError, field_error
from app.core.permissions import CurrentUser
from app.db.base import CalendarEventStatus, RsvpStatus, UserStatus
from app.db.models import CalendarEvent, CalendarEventAttendee, User
from app.domains.calendar import timeutil
from app.domains.calendar.service import check_range

Interval = tuple[datetime, datetime]


@dataclass(slots=True)
class PersonBusy:
    user_id: uuid.UUID
    busy: list[Interval] = field(default_factory=list)


def merge(intervals: list[Interval], start: datetime, end: datetime) -> list[Interval]:
    """Cut to [start, end) and glue overlapping or touching intervals together."""
    merged: list[Interval] = []
    for begin, finish in sorted((max(b, start), min(f, end)) for b, f in intervals):
        if begin >= finish:
            continue
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((begin, finish))
    return merged


async def free_busy(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    *,
    user_ids: list[uuid.UUID],
    start_at: datetime,
    end_at: datetime,
) -> list[PersonBusy]:
    timeutil.require_aware(start_at, "start_at")
    timeutil.require_aware(end_at, "end_at")
    check_range(start_at, end_at, settings, field_name="end_at")
    wanted = list(dict.fromkeys(user_ids))
    if len(wanted) > settings.calendar_free_busy_max_users:
        raise ValidationError.single(
            "user_ids",
            "TOO_MANY_USERS",
            f"At most {settings.calendar_free_busy_max_users} people per request",
        )
    org_id = user.organization_id
    known = set(
        await session.scalars(
            select(User.id).where(
                User.id.in_(wanted), User.organization_id == org_id, User.status == UserStatus.active
            )
        )
    )
    unknown = [str(i) for i in wanted if i not in known]
    if unknown:
        # one foreign or unknown id rejects the request: no partial answer to probe with
        raise ValidationError(
            "Some users are not active users of your company",
            errors=[field_error("user_ids", "USER_NOT_FOUND", user_id) for user_id in unknown],
        )

    occupied = (
        CalendarEvent.organization_id == org_id,
        CalendarEvent.status == CalendarEventStatus.confirmed,
        CalendarEvent.is_busy.is_(True),
        CalendarEvent.start_at < end_at,
        CalendarEvent.end_at > start_at,
    )
    own = select(CalendarEvent.owner_id, CalendarEvent.start_at, CalendarEvent.end_at).where(
        CalendarEvent.owner_id.in_(wanted), *occupied
    )
    invited = (
        select(CalendarEventAttendee.user_id, CalendarEvent.start_at, CalendarEvent.end_at)
        .join(CalendarEvent, CalendarEvent.id == CalendarEventAttendee.event_id)
        .where(
            CalendarEventAttendee.user_id.in_(wanted),
            CalendarEventAttendee.organization_id == org_id,
            CalendarEventAttendee.rsvp_status != RsvpStatus.declined,
            *occupied,
        )
    )
    intervals: dict[uuid.UUID, list[Interval]] = {user_id: [] for user_id in wanted}
    for stmt in (own, invited):
        for person_id, begin, finish in await session.execute(stmt):
            intervals[person_id].append((begin, finish))
    return [PersonBusy(user_id=i, busy=merge(intervals[i], start_at, end_at)) for i in wanted]
