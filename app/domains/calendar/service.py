"""Reading the calendar: events of a range and one event, already reduced to what the viewer may see.

Everything comes from PostgreSQL. Google events are read from their local copy (`external_google`
rows), so a request never waits for Google.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.config import Settings
from app.core.errors import NotFoundError, ValidationError
from app.core.permissions import CurrentUser
from app.db.base import CalendarEventStatus, CalendarEventType, RsvpStatus
from app.db.models import Assignment, CalendarEvent, CalendarEventAttendee, Lesson, LessonVersion, User
from app.domains.calendar import access, timeutil
from app.domains.calendar.access import Viewer, Visibility

# Local midnights of two zones are at most 26 hours apart (UTC+14 and UTC-12): an all-day event that
# touches the requested local dates always lies within the requested instants widened by this much.
ZONE_SPREAD = timedelta(hours=26)


@dataclass(slots=True)
class EventView:
    """An event as one viewer sees it. With `busy` visibility only the interval may be used."""

    event: CalendarEvent
    visibility: Visibility
    organizer: User | None = None
    attendees: list[tuple[CalendarEventAttendee, User]] = field(default_factory=list)
    my_rsvp: RsvpStatus | None = None
    lesson: Lesson | None = None
    # study slots and deadlines: the assignment they belong to and the lesson version assigned
    assignment: Assignment | None = None
    lesson_version: LessonVersion | None = None
    can_edit: bool = False
    can_cancel: bool = False
    can_rsvp: bool = False


@dataclass(slots=True)
class RangeResult:
    owner_id: uuid.UUID
    start: datetime
    end: datetime
    items: list[EventView]
    truncated: bool


def check_range(start: datetime, end: datetime, settings: Settings, field_name: str = "end") -> None:
    if end <= start:
        raise ValidationError.single(
            field_name, "INVALID_RANGE", f"{field_name} must be later than the start"
        )
    if end - start > timedelta(days=settings.calendar_max_range_days):
        raise ValidationError.single(
            field_name,
            "RANGE_TOO_LARGE",
            f"The range may span at most {settings.calendar_max_range_days} days",
        )


def _in_range(start: datetime, end: datetime, tz_name: str | None) -> ColumnElement[bool]:
    """Events that intersect [start, end). Touching borders do not count: an event that ends exactly
    at `start` or begins exactly at `end` is outside. All-day events are matched by local dates."""
    first, last_exclusive = timeutil.local_dates(start, end, timeutil.zone(tz_name) if tz_name else None)
    return and_(
        # index-friendly superset of both branches below
        CalendarEvent.end_at > start - ZONE_SPREAD,
        CalendarEvent.start_at < end + ZONE_SPREAD,
        or_(
            and_(
                CalendarEvent.all_day.is_(False),
                CalendarEvent.start_at < end,
                CalendarEvent.end_at > start,
            ),
            and_(
                CalendarEvent.all_day.is_(True),
                CalendarEvent.start_date < last_exclusive,
                CalendarEvent.end_date > first,
            ),
        ),
    )


async def list_events(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    *,
    start: datetime,
    end: datetime,
    tz_name: str | None = None,
    user_id: uuid.UUID | None = None,
) -> RangeResult:
    """Calendar of the user themself or, with `user_id`, of a colleague as the viewer may see it."""
    timeutil.require_aware(start, "start")
    timeutil.require_aware(end, "end")
    check_range(start, end, settings)
    in_range = _in_range(start, end, tz_name)
    owner = None
    if user_id is not None and user_id != user.id:
        owner = await access.colleague(session, user, user_id)
    viewer = await access.viewer_of(session, user, owner)
    target_id = owner.id if owner else user.id
    org_id = user.organization_id
    cap = settings.calendar_max_events_per_request

    confirmed = CalendarEvent.status == CalendarEventStatus.confirmed
    own = (
        select(CalendarEvent)
        .where(
            CalendarEvent.organization_id == org_id,
            CalendarEvent.owner_id == target_id,
            confirmed,
            in_range,
        )
        .order_by(CalendarEvent.start_at, CalendarEvent.id)
        .limit(cap + 1)
    )
    invited = (
        select(CalendarEvent)
        .join(CalendarEventAttendee, CalendarEventAttendee.event_id == CalendarEvent.id)
        .where(
            CalendarEventAttendee.user_id == target_id,
            CalendarEventAttendee.organization_id == org_id,
            CalendarEvent.organization_id == org_id,
            confirmed,
            in_range,
        )
        .order_by(CalendarEvent.start_at, CalendarEvent.id)
        .limit(cap + 1)
    )
    found: dict[uuid.UUID, CalendarEvent] = {}
    for stmt in (own, invited):
        for event in await session.scalars(stmt):
            found[event.id] = event
    events = sorted(found.values(), key=lambda e: (e.start_at, str(e.id)))
    truncated = len(events) > cap
    views = await build_views(session, viewer, settings, events[:cap])
    return RangeResult(owner_id=target_id, start=start, end=end, items=views, truncated=truncated)


async def get_event(
    session: AsyncSession, user: CurrentUser, settings: Settings, event_id: uuid.UUID
) -> EventView:
    """One event with all details. Anything the viewer may not see in full is the same 404."""
    event = await session.scalar(
        select(CalendarEvent).where(
            CalendarEvent.id == event_id, CalendarEvent.organization_id == user.organization_id
        )
    )
    if event is None:
        raise NotFoundError("Event not found")
    owner = None if event.owner_id == user.id else await session.get(User, event.owner_id)
    viewer = await access.viewer_of(session, user, owner)
    views = await build_views(session, viewer, settings, [event])
    if not views or views[0].visibility != Visibility.full:
        raise NotFoundError("Event not found")
    return views[0]


async def build_views(
    session: AsyncSession, viewer: Viewer, settings: Settings, events: list[CalendarEvent]
) -> list[EventView]:
    """Apply the visibility rules and load details only for the events shown in full."""
    user = viewer.user
    meeting_ids = [e.id for e in events if e.type == CalendarEventType.internal_meeting]
    my_answers: dict[uuid.UUID, RsvpStatus] = {}
    if meeting_ids:
        rows = await session.execute(
            select(CalendarEventAttendee.event_id, CalendarEventAttendee.rsvp_status).where(
                CalendarEventAttendee.event_id.in_(meeting_ids),
                CalendarEventAttendee.user_id == user.id,
                CalendarEventAttendee.organization_id == user.organization_id,
            )
        )
        my_answers = {event_id: status for event_id, status in rows}

    views: list[EventView] = []
    for event in events:
        is_attendee = event.id in my_answers
        seen = access.visibility(viewer, event, is_attendee=is_attendee, settings=settings)
        if seen == Visibility.hidden:
            continue
        view = EventView(event=event, visibility=seen)
        if seen == Visibility.full:
            view.my_rsvp = my_answers.get(event.id)
            view.can_edit = access.can_edit(user, event, settings)
            view.can_cancel = access.can_cancel(user, event, settings)
            view.can_rsvp = access.can_rsvp(user, event, is_attendee=is_attendee)
        views.append(view)

    full = [v for v in views if v.visibility == Visibility.full]
    await _load_details(session, user, full)
    return views


async def _load_details(session: AsyncSession, user: CurrentUser, views: list[EventView]) -> None:
    """Organizer, attendees and lesson for fully visible events: three queries for any number of events."""
    if not views:
        return
    org_id = user.organization_id
    meetings = [v for v in views if v.event.type == CalendarEventType.internal_meeting]
    attendees: dict[uuid.UUID, list[tuple[CalendarEventAttendee, User]]] = {}
    if meetings:
        rows = await session.execute(
            select(CalendarEventAttendee, User)
            .join(User, User.id == CalendarEventAttendee.user_id)
            .where(
                CalendarEventAttendee.event_id.in_([v.event.id for v in meetings]),
                CalendarEventAttendee.organization_id == org_id,
                User.organization_id == org_id,
            )
            .order_by(User.last_name, User.first_name, User.id)
        )
        for attendee, person in rows:
            attendees.setdefault(attendee.event_id, []).append((attendee, person))
        organizers = {
            person.id: person
            for person in await session.scalars(
                select(User).where(
                    User.id.in_({v.event.owner_id for v in meetings}), User.organization_id == org_id
                )
            )
        }
        for view in meetings:
            view.attendees = attendees.get(view.event.id, [])
            view.organizer = organizers.get(view.event.owner_id)

    lesson_ids = {v.event.lesson_id for v in views if v.event.lesson_id is not None}
    if lesson_ids:
        lessons = {
            lesson.id: lesson
            for lesson in await session.scalars(select(Lesson).where(Lesson.id.in_(lesson_ids)))
        }
        for view in views:
            if view.event.lesson_id is not None:
                view.lesson = lessons.get(view.event.lesson_id)

    assignment_ids = {v.event.assignment_id for v in views if v.event.assignment_id is not None}
    if assignment_ids:
        rows = await session.execute(
            select(Assignment, LessonVersion)
            .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
            .where(Assignment.id.in_(assignment_ids), Assignment.organization_id == org_id)
        )
        found = {assignment.id: (assignment, version) for assignment, version in rows}
        for view in views:
            if view.event.assignment_id in found:
                view.assignment, view.lesson_version = found[view.event.assignment_id]
