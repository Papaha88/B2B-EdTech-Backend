"""Corporate calendar use cases (docs/AGENTS.md §24).

Every query is scoped by the caller's ``organization_id``; objects of other
tenants answer with the same 404 as missing ones.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.assignments.models import Assignment
from app.audit.service import record_action
from app.calendar.models import CalendarEvent, CalendarEventAttendee
from app.departments.models import Department
from app.events.outbox import emit_event
from app.infrastructure.config import get_settings
from app.infrastructure.db.base import utcnow
from app.lessons.models import Lesson, LessonVersion
from app.notifications.service import enqueue_email
from app.users.models import User

OPEN_ASSIGNMENT_STATUSES = ("assigned", "in_progress")
# Deadlines of these assignments are drawn on the grid (a missed one stays on its day).
DEADLINE_ASSIGNMENT_STATUSES = ("assigned", "in_progress", "expired")
MAX_EVENT_DURATION = timedelta(days=7)


# ---------------------------------------------------------------- validation


def parse_zone(name: str | None) -> str:
    """Validate an IANA zone name; ``None`` means UTC."""
    name = "UTC" if name is None else name.strip()
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValidationError(
            "Unknown time zone",
            errors=[{"field": "timezone", "code": "INVALID_TIMEZONE"}],
        ) from None
    return name


def _validate_range(start_at: datetime, end_at: datetime) -> tuple[datetime, datetime]:
    start_at, end_at = start_at.astimezone(UTC), end_at.astimezone(UTC)
    if end_at <= start_at:
        raise ValidationError(
            "end_at must be after start_at",
            errors=[{"field": "end_at", "code": "INVALID_RANGE"}],
        )
    if end_at - start_at > MAX_EVENT_DURATION:
        raise ValidationError(
            "Event is longer than 7 days",
            errors=[{"field": "end_at", "code": "EVENT_TOO_LONG"}],
        )
    return start_at, end_at


def _clean_title(title: str | None) -> str:
    title = (title or "").strip()
    if not title:
        raise ValidationError(
            "Title is required",
            errors=[{"field": "title", "code": "REQUIRED_FIELD_MISSING"}],
        )
    return title


def _validate_meeting_url(url: str) -> str:
    url = url.strip()
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or any(ch.isspace() for ch in url)
    ):
        raise ValidationError(
            "Meeting link must be an https URL",
            errors=[{"field": "custom_meeting_url", "code": "INVALID_MEETING_URL"}],
        )
    return url


def _apply_conference(
    event: CalendarEvent, *, auto_google_meet: bool, custom_url: str | None
) -> None:
    """Auto-generated Meet and a custom link exclude each other."""
    if auto_google_meet and custom_url:
        raise ValidationError(
            "auto_create_google_meet and custom_meeting_url are mutually exclusive",
            errors=[{"field": "custom_meeting_url", "code": "MEETING_LINK_CONFLICT"}],
        )
    if custom_url:
        event.meeting_url = _validate_meeting_url(custom_url)
        event.meeting_url_source = "custom"
        event.conference_status = None
    elif auto_google_meet:
        # Fulfilled by the Google exporter; until then no link exists.
        if event.meeting_url_source != "google_meet":
            event.meeting_url = None
            event.meeting_url_source = None
            event.conference_status = "pending"
    else:
        event.meeting_url = None
        event.meeting_url_source = None
        event.conference_status = None


# ------------------------------------------------------------- shared lookups


async def _expand_department(
    session: AsyncSession, *, organization_id: uuid.UUID, department_id: uuid.UUID
) -> list[uuid.UUID]:
    department = await session.get(Department, department_id)
    if department is None or department.organization_id != organization_id:
        raise NotFoundError("Department not found")
    rows = await session.execute(
        select(User.id)
        .join(Department, User.department_id == Department.id)
        .where(
            User.organization_id == organization_id,
            User.status == "active",
            Department.path.like(department.path + "%"),
        )
    )
    return [row[0] for row in rows]


async def _resolve_attendees(
    session: AsyncSession,
    *,
    organizer: User,
    attendee_ids: list[uuid.UUID],
    department_id: uuid.UUID | None,
) -> dict[uuid.UUID, User]:
    """Invited colleagues (organizer excluded), from ids and/or a department subtree."""
    wanted = dict.fromkeys(attendee_ids)
    if department_id is not None:
        for user_id in await _expand_department(
            session, organization_id=organizer.organization_id, department_id=department_id
        ):
            wanted.setdefault(user_id)
    wanted.pop(organizer.id, None)
    if len(wanted) + 1 > get_settings().calendar_max_attendees:
        raise ValidationError(
            "Too many attendees",
            errors=[{"field": "attendee_ids", "code": "TOO_MANY_ATTENDEES"}],
        )
    if not wanted:
        return {}
    users = {
        user.id: user
        for user in (
            await session.execute(
                select(User).where(
                    User.organization_id == organizer.organization_id,
                    User.id.in_(list(wanted)),
                    User.status == "active",
                )
            )
        ).scalars()
    }
    if len(users) != len(wanted):
        # Unknown, inactive and foreign-tenant ids look the same.
        raise NotFoundError("User not found")
    return users


async def _check_lesson(
    session: AsyncSession, organization_id: uuid.UUID, lesson_id: uuid.UUID
) -> Lesson:
    lesson = await session.get(Lesson, lesson_id)
    if lesson is None or lesson.organization_id != organization_id:
        raise NotFoundError("Lesson not found")
    return lesson


async def _attendee_rows(
    session: AsyncSession, event_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[tuple[CalendarEventAttendee, User]]]:
    result: dict[uuid.UUID, list[tuple[CalendarEventAttendee, User]]] = {}
    if not event_ids:
        return result
    rows = await session.execute(
        select(CalendarEventAttendee, User)
        .join(User, User.id == CalendarEventAttendee.user_id)
        .where(CalendarEventAttendee.event_id.in_(event_ids))
        .order_by(User.last_name, User.first_name, User.id)
    )
    for attendee, user in rows:
        result.setdefault(attendee.event_id, []).append((attendee, user))
    return result


def _full_name(user: User) -> str:
    return f"{user.first_name} {user.last_name}".strip()


def iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def serialize_event(
    event: CalendarEvent,
    attendees: list[tuple[CalendarEventAttendee, User]],
    *,
    viewer_id: uuid.UUID,
) -> dict[str, Any]:
    is_meeting = event.type == "internal_meeting"
    my_rsvp = next((a.rsvp_status for a, _ in attendees if a.user_id == viewer_id), None)
    return {
        "id": str(event.id),
        "type": event.type,
        "status": event.status,
        "title": event.title,
        "description": event.description,
        "start_at": iso_utc(event.start_at),
        "end_at": iso_utc(event.end_at),
        "timezone": event.timezone,
        "all_day": event.all_day,
        "local_date": event.local_date.isoformat() if event.local_date else None,
        "end_local_date": event.local_end_date.isoformat() if event.local_end_date else None,
        "version": event.version,
        "owner_id": str(event.owner_id),
        "organizer_id": str(event.organizer_id) if event.organizer_id else None,
        "lesson_id": str(event.lesson_id) if event.lesson_id else None,
        "assignment_id": str(event.assignment_id) if event.assignment_id else None,
        "department_id": str(event.department_id) if event.department_id else None,
        "meeting_url": event.meeting_url,
        "meeting_url_source": event.meeting_url_source,
        "conference_status": event.conference_status,
        "my_rsvp": my_rsvp,
        "attendees": [
            {
                "user_id": str(user.id),
                "name": _full_name(user),
                "email": user.email,
                "rsvp_status": attendee.rsvp_status,
                "is_organizer": user.id == event.organizer_id,
            }
            for attendee, user in (attendees if is_meeting else [])
        ],
        # Google cache is a read-only mirror until write-back ships; deadlines are system-owned.
        "readonly": event.type in ("external_google", "lesson_deadline"),
    }


async def _event_response(
    session: AsyncSession, event: CalendarEvent, viewer_id: uuid.UUID
) -> dict[str, Any]:
    rows = await _attendee_rows(session, [event.id])
    return serialize_event(event, rows.get(event.id, []), viewer_id=viewer_id)


async def _load_event(
    session: AsyncSession,
    user: User,
    event_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> tuple[CalendarEvent, list[tuple[CalendarEventAttendee, User]]]:
    """The event as seen by ``user``; anything not visible to them is a 404."""
    query = select(CalendarEvent).where(
        CalendarEvent.id == event_id, CalendarEvent.organization_id == user.organization_id
    )
    if for_update:
        query = query.with_for_update()
    event = (await session.execute(query)).scalar_one_or_none()
    if event is None:
        raise NotFoundError("Event not found")
    attendees = (await _attendee_rows(session, [event.id])).get(event.id, [])
    invited = event.type == "internal_meeting" and any(a.user_id == user.id for a, _ in attendees)
    if event.owner_id != user.id and not invited:
        raise NotFoundError("Event not found")
    return event, attendees


# ------------------------------------------------------------- notifications


def _when(event: CalendarEvent) -> str:
    zone = ZoneInfo(event.timezone)
    start, end = event.start_at.astimezone(zone), event.end_at.astimezone(zone)
    end_part = f"{end:%H:%M}" if start.date() == end.date() else f"{end:%Y-%m-%d %H:%M}"
    return f"{start:%Y-%m-%d %H:%M}-{end_part} ({event.timezone})"


async def _notify(
    session: AsyncSession,
    template: str,
    event: CalendarEvent,
    organizer: User,
    recipients: list[User],
) -> None:
    base = get_settings().public_base_url.rstrip("/")
    for recipient in recipients:
        await enqueue_email(
            session,
            recipient_email=recipient.email,
            template=template,
            organization_id=event.organization_id,
            payload={
                "first_name": recipient.first_name,
                "organizer_name": _full_name(organizer),
                "title": event.title,
                "when": _when(event),
                "meeting_url": event.meeting_url or "-",
                "calendar_url": f"{base}/calendar",
            },
        )


async def _emit(
    session: AsyncSession,
    event_type: str,
    event: CalendarEvent,
    actor: User,
    **payload: Any,
) -> None:
    """Outbox event + audit record; neither carries titles or descriptions."""
    await emit_event(
        session,
        event_type=event_type,
        aggregate_type="calendar_event",
        aggregate_id=event.id,
        actor_id=actor.id,
        organization_id=event.organization_id,
        department_id=event.department_id,
        payload={"type": event.type, "version": event.version, **payload},
    )
    await record_action(
        session,
        organization_id=event.organization_id,
        actor_id=actor.id,
        action=event_type,
        target_type="calendar_event",
        target_id=event.id,
        department_id=event.department_id,
        metadata={"type": event.type, **payload},
    )


# -------------------------------------------------------------------- create


async def _open_assignment(
    session: AsyncSession,
    user: User,
    *,
    assignment_id: uuid.UUID | None,
    lesson_id: uuid.UUID | None,
) -> Assignment:
    if assignment_id is None and lesson_id is None:
        raise ValidationError(
            "lesson_id or assignment_id is required for a study slot",
            errors=[{"field": "lesson_id", "code": "REQUIRED_FIELD_MISSING"}],
        )
    query = select(Assignment).where(
        Assignment.organization_id == user.organization_id,
        Assignment.employee_id == user.id,
        Assignment.status.in_(OPEN_ASSIGNMENT_STATUSES),
    )
    if assignment_id is not None:
        query = query.where(Assignment.id == assignment_id)
    if lesson_id is not None:
        query = query.where(Assignment.lesson_id == lesson_id)
    assignment = (
        await session.execute(query.order_by(Assignment.created_at.desc()).limit(1))
    ).scalar_one_or_none()
    if assignment is None:
        # Not assigned, already finished, or someone else's: same answer.
        raise NotFoundError("Assignment not found")
    lesson = await session.get(Lesson, assignment.lesson_id)
    if lesson is None or lesson.status != "published":
        raise NotFoundError("Assignment not found")
    return assignment


def slot_minutes(duration_seconds: int | None) -> int:
    if not duration_seconds or duration_seconds <= 0:
        return get_settings().calendar_default_study_slot_minutes
    return max(1, math.ceil(duration_seconds / 60))


async def _assignment_duration(session: AsyncSession, assignment: Assignment) -> int | None:
    version = await session.get(LessonVersion, assignment.lesson_version_id)
    if version is not None and version.duration_seconds:
        return version.duration_seconds
    lesson = await session.get(Lesson, assignment.lesson_id)
    return lesson.duration_seconds if lesson else None


async def create_event(
    session: AsyncSession,
    *,
    user: User,
    type: str,
    start_at: datetime,
    end_at: datetime | None,
    title: str | None = None,
    description: str | None = None,
    timezone: str = "UTC",
    attendee_ids: list[uuid.UUID] | None = None,
    department_id: uuid.UUID | None = None,
    linked_lesson_id: uuid.UUID | None = None,
    lesson_id: uuid.UUID | None = None,
    assignment_id: uuid.UUID | None = None,
    auto_create_google_meet: bool = False,
    custom_meeting_url: str | None = None,
    client_request_id: str | None = None,
) -> dict[str, Any]:
    if client_request_id:
        existing = (
            await session.execute(
                select(CalendarEvent).where(
                    CalendarEvent.owner_id == user.id,
                    CalendarEvent.client_request_id == client_request_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return await _event_response(session, existing, user.id)

    zone = parse_zone(timezone)
    event = CalendarEvent(
        organization_id=user.organization_id,
        owner_id=user.id,
        type=type,
        timezone=zone,
        description=(description or "").strip() or None,
        created_by=user.id,
        client_request_id=client_request_id,
    )
    invited: dict[uuid.UUID, User] = {}

    if type == "study_slot":
        if attendee_ids or department_id or auto_create_google_meet or custom_meeting_url:
            raise ValidationError(
                "A study slot is personal: no attendees or meeting link",
                errors=[{"field": "type", "code": "INVALID_FOR_STUDY_SLOT"}],
            )
        assignment = await _open_assignment(
            session, user, assignment_id=assignment_id, lesson_id=lesson_id
        )
        lesson = await session.get(Lesson, assignment.lesson_id)
        event.lesson_id, event.assignment_id = assignment.lesson_id, assignment.id
        event.title = (title or "").strip() or lesson.title
        if end_at is None:
            minutes = slot_minutes(await _assignment_duration(session, assignment))
            end_at = start_at + timedelta(minutes=minutes)
    elif type == "internal_meeting":
        if end_at is None:
            raise ValidationError(
                "end_at is required",
                errors=[{"field": "end_at", "code": "REQUIRED_FIELD_MISSING"}],
            )
        event.title = _clean_title(title)
        event.organizer_id = user.id
        if linked_lesson_id is not None:
            await _check_lesson(session, user.organization_id, linked_lesson_id)
            event.lesson_id = linked_lesson_id
        event.department_id = department_id
        _apply_conference(
            event, auto_google_meet=auto_create_google_meet, custom_url=custom_meeting_url
        )
        invited = await _resolve_attendees(
            session, organizer=user, attendee_ids=attendee_ids or [], department_id=department_id
        )
    else:
        raise ValidationError(
            "Unsupported event type",
            errors=[{"field": "type", "code": "UNSUPPORTED_EVENT_TYPE"}],
        )

    event.start_at, event.end_at = _validate_range(start_at, end_at)
    try:
        async with session.begin_nested():
            session.add(event)
            await session.flush()
    except IntegrityError:
        # A concurrent request with the same client_request_id won the race.
        if not client_request_id:
            raise
        existing = (
            await session.execute(
                select(CalendarEvent).where(
                    CalendarEvent.owner_id == user.id,
                    CalendarEvent.client_request_id == client_request_id,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            raise
        return await _event_response(session, existing, user.id)

    if type == "internal_meeting":
        now = utcnow()
        session.add(
            CalendarEventAttendee(
                organization_id=user.organization_id,
                event_id=event.id,
                user_id=user.id,
                rsvp_status="accepted",
                responded_at=now,
            )
        )
        for invitee in invited.values():
            session.add(
                CalendarEventAttendee(
                    organization_id=user.organization_id,
                    event_id=event.id,
                    user_id=invitee.id,
                )
            )
        await session.flush()
        await _notify(session, "calendar_invitation", event, user, list(invited.values()))
    await _emit(session, "calendar.event_created", event, user, attendees=len(invited))
    return await _event_response(session, event, user.id)


# -------------------------------------------------------------------- update


def _require_editable(event: CalendarEvent, user: User) -> None:
    if event.type in ("external_google", "lesson_deadline"):
        raise AuthorizationError("This event is read-only")
    editor = event.organizer_id if event.type == "internal_meeting" else event.owner_id
    if editor != user.id:
        raise AuthorizationError("Only the organizer can change this event")


async def update_event(
    session: AsyncSession,
    *,
    user: User,
    event_id: uuid.UUID,
    fields: dict[str, Any],
) -> dict[str, Any]:
    """Apply the PATCH body. ``fields`` holds only keys the client sent."""
    event, attendees = await _load_event(session, user, event_id, for_update=True)
    _require_editable(event, user)
    if event.status == "cancelled":
        raise ConflictError("Event is cancelled")
    expected = fields.get("expected_version")
    if expected is not None and expected != event.version:
        raise ConflictError(
            f"Event was changed (current version {event.version})",
            errors=[{"field": "expected_version", "code": "VERSION_CONFLICT"}],
        )

    is_meeting = event.type == "internal_meeting"
    if not is_meeting and fields.keys() & {
        "attendee_ids",
        "department_id",
        "linked_lesson_id",
        "auto_create_google_meet",
        "custom_meeting_url",
    }:
        raise ValidationError(
            "A study slot is personal: no attendees or meeting link",
            errors=[{"field": "type", "code": "INVALID_FOR_STUDY_SLOT"}],
        )

    if "title" in fields:
        event.title = _clean_title(fields["title"])
    if "description" in fields:
        event.description = (fields["description"] or "").strip() or None
    if "timezone" in fields and fields["timezone"] is not None:
        event.timezone = parse_zone(fields["timezone"])

    time_changed = False
    if fields.get("start_at") is not None or fields.get("end_at") is not None:
        duration = event.end_at - event.start_at
        new_start = fields["start_at"].astimezone(UTC) if fields.get("start_at") else event.start_at
        # Only start_at: moved, keeps its length. Only end_at: resized.
        new_end = (
            fields["end_at"].astimezone(UTC)
            if fields.get("end_at")
            else new_start + duration
        )
        new_start, new_end = _validate_range(new_start, new_end)
        time_changed = (new_start, new_end) != (event.start_at, event.end_at)
        event.start_at, event.end_at = new_start, new_end

    details_changed = time_changed or "title" in fields

    if is_meeting:
        if "linked_lesson_id" in fields:
            if fields["linked_lesson_id"] is None:
                event.lesson_id = None
            else:
                await _check_lesson(session, user.organization_id, fields["linked_lesson_id"])
                event.lesson_id = fields["linked_lesson_id"]
        if fields.keys() & {"auto_create_google_meet", "custom_meeting_url"}:
            before = event.meeting_url
            _apply_conference(
                event,
                auto_google_meet=bool(fields.get("auto_create_google_meet")),
                custom_url=fields.get("custom_meeting_url"),
            )
            details_changed = details_changed or before != event.meeting_url

        added: list[User] = []
        removed: list[User] = []
        if fields.keys() & {"attendee_ids", "department_id"}:
            current_ids = [a.user_id for a, _ in attendees]
            base_ids = (
                fields["attendee_ids"]
                if fields.get("attendee_ids") is not None
                else [uid for uid in current_ids if uid != user.id]
            )
            department_id = fields.get("department_id")
            if "department_id" in fields:
                event.department_id = department_id
            desired = await _resolve_attendees(
                session, organizer=user, attendee_ids=base_ids, department_id=department_id
            )
            current = {a.user_id: (a, u) for a, u in attendees}
            for uid, invitee in desired.items():
                if uid not in current:
                    session.add(
                        CalendarEventAttendee(
                            organization_id=user.organization_id,
                            event_id=event.id,
                            user_id=uid,
                        )
                    )
                    added.append(invitee)
            for uid, (row, member) in current.items():
                if uid != user.id and uid not in desired:
                    await session.delete(row)
                    removed.append(member)
            attendees = [(a, u) for uid, (a, u) in current.items() if uid == user.id or uid in desired]

        if time_changed:
            # The invitation was for another time: everybody answers again.
            for row, member in attendees:
                if member.id != user.id and row.rsvp_status != "needs_action":
                    row.rsvp_status, row.responded_at = "needs_action", None

        event.version += 1
        await session.flush()
        stay = [u for _, u in attendees if u.id != user.id]
        await _notify(session, "calendar_invitation", event, user, added)
        await _notify(session, "calendar_cancelled", event, user, removed)
        if details_changed:
            await _notify(session, "calendar_updated", event, user, stay)
    else:
        event.version += 1
        await session.flush()

    await _emit(session, "calendar.event_updated", event, user, time_changed=time_changed)
    return await _event_response(session, event, user.id)


# -------------------------------------------------------------------- cancel


async def cancel_event(session: AsyncSession, *, user: User, event_id: uuid.UUID) -> None:
    """Soft-cancel. Repeating the call is a no-op."""
    event, attendees = await _load_event(session, user, event_id, for_update=True)
    _require_editable(event, user)
    if event.status == "cancelled":
        return
    event.status = "cancelled"
    event.cancelled_at = utcnow()
    event.version += 1
    await session.flush()
    if event.type == "internal_meeting":
        await _notify(
            session,
            "calendar_cancelled",
            event,
            user,
            [u for a, u in attendees if u.id != user.id],
        )
    await _emit(session, "calendar.event_cancelled", event, user)


# ---------------------------------------------------------------------- RSVP


async def set_rsvp(
    session: AsyncSession, *, user: User, event_id: uuid.UUID, status: str
) -> dict[str, Any]:
    event, attendees = await _load_event(session, user, event_id)
    row = next((a for a, _ in attendees if a.user_id == user.id), None)
    if event.type != "internal_meeting" or row is None:
        # Only invitees answer; an owner of their own slot has nothing to answer.
        raise NotFoundError("Event not found")
    if event.status == "cancelled":
        raise ConflictError("Event is cancelled")
    if row.rsvp_status != status:
        row.rsvp_status = status
        row.responded_at = utcnow()
        await session.flush()
        await _emit(session, "calendar.rsvp_responded", event, user, rsvp=status)
    return serialize_event(event, attendees, viewer_id=user.id)


# ---------------------------------------------------------------------- read


def all_day_bounds(
    local_date: date, local_end_date: date, zone_name: str
) -> tuple[datetime, datetime]:
    """UTC bounds of whole local days ``[local_date, local_end_date)`` in a zone.

    A day is 23, 24 or 25 hours long across a DST change; that is why all-day
    items keep their dates and only derive the instants from them.
    """
    zone = ZoneInfo(zone_name)
    start = datetime.combine(local_date, time.min, tzinfo=zone)
    end = datetime.combine(local_end_date, time.min, tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def set_all_day(
    event: CalendarEvent,
    local_date: date,
    local_end_date: date | None = None,
    zone_name: str | None = None,
) -> None:
    """Make ``event`` an all-day item on the given local dates (end exclusive).

    The one way to fill the all-day columns: it keeps ``local_date`` /
    ``local_end_date`` and the UTC range consistent. ``local_end_date`` defaults
    to the next day.
    """
    zone_name = parse_zone(zone_name or event.timezone)
    local_end_date = local_end_date or local_date + timedelta(days=1)
    if local_end_date <= local_date:
        raise ValidationError(
            "An all-day item must cover at least one day",
            errors=[{"field": "end_date", "code": "INVALID_RANGE"}],
        )
    event.timezone = zone_name
    event.all_day = True
    event.local_date, event.local_end_date = local_date, local_end_date
    event.start_at, event.end_at = all_day_bounds(local_date, local_end_date, zone_name)


def deadline_bounds(due_at: datetime, zone_name: str) -> tuple[date, datetime, datetime]:
    """The all-day cell of a deadline: local calendar date and its UTC bounds."""
    day = due_at.astimezone(ZoneInfo(zone_name)).date()
    start, end = all_day_bounds(day, day + timedelta(days=1), zone_name)
    return day, start, end


def _check_window(start: datetime, end: datetime, max_days: int) -> tuple[datetime, datetime]:
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end <= start:
        raise ValidationError(
            "end must be after start", errors=[{"field": "end", "code": "INVALID_RANGE"}]
        )
    if end - start > timedelta(days=max_days):
        raise ValidationError(
            f"Window is wider than {max_days} days",
            errors=[{"field": "end", "code": "RANGE_TOO_WIDE"}],
        )
    return start, end


def _deadline_item(
    *,
    item_id: str,
    title: str,
    start_at: datetime,
    end_at: datetime,
    zone_name: str,
    local_date: date,
    local_end_date: date,
    employee_id: uuid.UUID,
    assignment: Assignment,
    lesson_id: uuid.UUID,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "lesson_deadline",
        "status": "confirmed",
        "title": title,
        "start_at": iso_utc(start_at),
        "end_at": iso_utc(end_at),
        "timezone": zone_name,
        "all_day": True,
        "local_date": local_date.isoformat(),
        "end_local_date": local_end_date.isoformat(),
        "owner_id": str(employee_id),
        "lesson_id": str(lesson_id),
        "assignment_id": str(assignment.id),
        "due_at": iso_utc(assignment.due_at) if assignment.due_at else None,
        "is_required": assignment.is_required,
        "assignment_status": assignment.status,
        "readonly": True,
    }


async def list_deadlines(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    start: datetime,
    end: datetime,
    zone_name: str,
) -> list[dict[str, Any]]:
    """Assignment deadlines as all-day items in ``[start, end)``.

    Stored ``lesson_deadline`` rows are shown with the local date they were saved
    with (in their own zone, whoever looks). An assignment without a stored row
    gets its deadline derived on read in the viewer's zone ``zone_name``.
    """
    items: list[dict[str, Any]] = []

    stored = await session.execute(
        select(CalendarEvent, Assignment)
        .join(Assignment, Assignment.id == CalendarEvent.assignment_id)
        .where(
            CalendarEvent.organization_id == organization_id,
            CalendarEvent.owner_id == employee_id,
            CalendarEvent.type == "lesson_deadline",
            CalendarEvent.status == "confirmed",
            CalendarEvent.start_at < end,
            CalendarEvent.end_at > start,
            Assignment.organization_id == organization_id,
            Assignment.status.in_(DEADLINE_ASSIGNMENT_STATUSES),
        )
        .order_by(CalendarEvent.start_at, CalendarEvent.id)
    )
    for event, assignment in stored:
        items.append(
            _deadline_item(
                item_id=str(event.id),
                title=event.title,
                start_at=event.start_at,
                end_at=event.end_at,
                zone_name=event.timezone,
                local_date=event.local_date,
                local_end_date=event.local_end_date,
                employee_id=employee_id,
                assignment=assignment,
                lesson_id=event.lesson_id or assignment.lesson_id,
            )
        )

    has_stored_row = exists().where(
        CalendarEvent.assignment_id == Assignment.id,
        CalendarEvent.type == "lesson_deadline",
    )
    rows = await session.execute(
        select(Assignment, Lesson)
        .join(Lesson, Lesson.id == Assignment.lesson_id)
        .where(
            Assignment.organization_id == organization_id,
            Assignment.employee_id == employee_id,
            Assignment.status.in_(DEADLINE_ASSIGNMENT_STATUSES),
            Assignment.due_at.is_not(None),
            # Wide margin; the exact test below uses the viewer's local day.
            Assignment.due_at >= start - timedelta(days=2),
            Assignment.due_at < end + timedelta(days=2),
            Lesson.organization_id == organization_id,
            ~has_stored_row,
        )
        .order_by(Assignment.due_at, Assignment.id)
    )
    for assignment, lesson in rows:
        day, cell_start, cell_end = deadline_bounds(assignment.due_at, zone_name)
        if cell_end <= start or cell_start >= end:
            continue
        items.append(
            _deadline_item(
                item_id=f"deadline:{assignment.id}",
                title=lesson.title,
                start_at=cell_start,
                end_at=cell_end,
                zone_name=zone_name,
                local_date=day,
                local_end_date=day + timedelta(days=1),
                employee_id=employee_id,
                assignment=assignment,
                lesson_id=lesson.id,
            )
        )
    return items


async def list_events(
    session: AsyncSession,
    *,
    user: User,
    start: datetime,
    end: datetime,
    timezone: str | None = None,
) -> dict[str, Any]:
    """The caller's own calendar for a window (no waiting on Google)."""
    start, end = _check_window(start, end, get_settings().calendar_max_range_days)
    zone = parse_zone(timezone)
    invited = exists().where(
        CalendarEventAttendee.event_id == CalendarEvent.id,
        CalendarEventAttendee.user_id == user.id,
    )
    events = list(
        (
            await session.execute(
                select(CalendarEvent)
                .where(
                    CalendarEvent.organization_id == user.organization_id,
                    CalendarEvent.status == "confirmed",
                    # Deadlines come from list_deadlines (stored rows + derived).
                    CalendarEvent.type != "lesson_deadline",
                    CalendarEvent.start_at < end,
                    CalendarEvent.end_at > start,
                    # Google cache is private to its owner; meetings are shared with invitees.
                    or_(
                        CalendarEvent.owner_id == user.id,
                        and_(CalendarEvent.type == "internal_meeting", invited),
                    ),
                )
                .order_by(CalendarEvent.start_at, CalendarEvent.id)
            )
        ).scalars()
    )
    attendees = await _attendee_rows(
        session, [e.id for e in events if e.type == "internal_meeting"]
    )
    items = [serialize_event(e, attendees.get(e.id, []), viewer_id=user.id) for e in events]
    items += await list_deadlines(
        session,
        organization_id=user.organization_id,
        employee_id=user.id,
        start=start,
        end=end,
        zone_name=zone,
    )
    items.sort(key=lambda item: (item["start_at"], item["id"]))
    return {"start_at": iso_utc(start), "end_at": iso_utc(end), "timezone": zone, "items": items}


async def list_employee_deadlines(
    session: AsyncSession,
    *,
    admin: User,
    employee_id: uuid.UUID,
    start: datetime,
    end: datetime,
    timezone: str | None = None,
) -> dict[str, Any]:
    """An employee's study deadlines for an administrator — and nothing else."""
    if admin.role_code != "admin":
        # Manager scope by department is not agreed yet (docs §24.9).
        raise AuthorizationError("Insufficient permissions")
    start, end = _check_window(start, end, get_settings().calendar_max_range_days)
    zone = parse_zone(timezone)
    employee = await session.get(User, employee_id)
    if employee is None or employee.organization_id != admin.organization_id:
        raise NotFoundError("Employee not found")
    items = await list_deadlines(
        session,
        organization_id=admin.organization_id,
        employee_id=employee_id,
        start=start,
        end=end,
        zone_name=zone,
    )
    return {"start_at": iso_utc(start), "end_at": iso_utc(end), "timezone": zone, "items": items}


async def list_study_lessons(session: AsyncSession, *, user: User) -> list[dict[str, Any]]:
    """Panel data: the caller's assigned, unfinished lessons."""
    now = utcnow()
    rows = (
        await session.execute(
            select(Assignment, Lesson, LessonVersion.duration_seconds)
            .join(Lesson, Lesson.id == Assignment.lesson_id)
            .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
            .where(
                Assignment.organization_id == user.organization_id,
                Assignment.employee_id == user.id,
                Assignment.status.in_(OPEN_ASSIGNMENT_STATUSES),
                Lesson.organization_id == user.organization_id,
                Lesson.status == "published",
            )
            .order_by(
                Assignment.due_at.is_(None),
                Assignment.due_at,
                Assignment.is_required.desc(),
                Assignment.created_at,
                Assignment.id,
            )
        )
    ).all()
    next_slots = dict(
        (
            await session.execute(
                select(CalendarEvent.assignment_id, func.min(CalendarEvent.start_at))
                .where(
                    CalendarEvent.organization_id == user.organization_id,
                    CalendarEvent.owner_id == user.id,
                    CalendarEvent.type == "study_slot",
                    CalendarEvent.status == "confirmed",
                    CalendarEvent.end_at > now,
                    CalendarEvent.assignment_id.in_([a.id for a, _, _ in rows]),
                )
                .group_by(CalendarEvent.assignment_id)
            )
        ).all()
    )
    return [
        {
            "assignment_id": str(a.id),
            "lesson_id": str(lesson.id),
            "title": lesson.title,
            "status": a.status,
            "is_required": a.is_required,
            "due_at": iso_utc(a.due_at) if a.due_at else None,
            "overdue": bool(a.due_at and a.due_at < now),
            "duration_seconds": duration or lesson.duration_seconds,
            "default_slot_minutes": slot_minutes(duration or lesson.duration_seconds),
            "next_slot_start_at": iso_utc(next_slots[a.id]) if a.id in next_slots else None,
        }
        for a, lesson, duration in rows
    ]


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_people(
    session: AsyncSession, *, user: User, query: str = "", limit: int = 20
) -> list[dict[str, Any]]:
    """Colleagues to invite, by name or e-mail — same tenant only."""
    stmt = select(User).where(
        User.organization_id == user.organization_id,
        User.status == "active",
        User.id != user.id,
    )
    query = query.strip()
    if query:
        pattern = f"%{_like_escape(query)}%"
        stmt = stmt.where(
            or_(
                User.email.ilike(pattern, escape="\\"),
                (User.first_name + " " + User.last_name).ilike(pattern, escape="\\"),
                (User.last_name + " " + User.first_name).ilike(pattern, escape="\\"),
            )
        )
    users = (
        await session.execute(stmt.order_by(User.last_name, User.first_name, User.id).limit(limit))
    ).scalars()
    return [
        {
            "user_id": str(u.id),
            "name": _full_name(u),
            "email": u.email,
            "position": u.position,
            "department_id": str(u.department_id) if u.department_id else None,
        }
        for u in users
    ]
