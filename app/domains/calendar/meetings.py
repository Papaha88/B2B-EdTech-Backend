"""Internal meetings: create, change, cancel.

Every change is one transaction: the event, its attendees, the audit record and an outbox event.
Mail and Google are not touched here - their workers react to the outbox event, and the pair
(event id, version) lets them recognise a repeated delivery.

Audit and outbox carry ids, times and counters only. Titles, descriptions and links stay in the
event itself, where the visibility rules apply.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.audit import record_action
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.db.base import CalendarEventStatus, CalendarEventType, GoogleAccountStatus, RsvpStatus, utcnow
from app.db.models import CalendarEvent, CalendarEventAttendee, CalendarGoogleAccount, User
from app.domains.calendar import access, google_export, mail, meet, people, timeutil
from app.domains.calendar.access import Visibility
from app.domains.lessons import service as lessons

EDITABLE_TYPES = (CalendarEventType.internal_meeting, CalendarEventType.study_slot)
# a study slot is the owner's own time: only when it happens can be changed here
SLOT_FIELDS = frozenset({"start_at", "end_at", "timezone"})


# --------------------------------------------------------------------------- validation


def interval(start_at: datetime, end_at: datetime, settings: Settings) -> tuple[datetime, datetime]:
    start = timeutil.require_aware(start_at, "start_at").astimezone(UTC)
    end = timeutil.require_aware(end_at, "end_at").astimezone(UTC)
    if end <= start:
        raise ValidationError.single("end_at", "INVALID_RANGE", "end_at must be later than start_at")
    if not (start.year >= 2000 and end.year <= 2100):
        raise ValidationError.single("start_at", "INVALID_RANGE", "The date is out of the supported range")
    if end - start > timedelta(hours=settings.calendar_max_meeting_hours):
        raise ValidationError.single(
            "end_at",
            "DURATION_TOO_LONG",
            f"An event may last at most {settings.calendar_max_meeting_hours} hours",
        )
    return start, end


def _title(value: str) -> str:
    title = " ".join(value.split())
    if not title:
        raise ValidationError.single("title", "TITLE_REQUIRED", "title must not be empty")
    return title


def _text(value: str | None) -> str | None:
    return (value or "").strip() or None


def _meeting_url(value: str | None) -> str | None:
    """A link people will click: http(s) with a host, nothing else (no javascript:, data:, mailto:)."""
    url = (value or "").strip()
    if not url:
        return None
    try:
        parts = urlsplit(url)
        valid = (
            parts.scheme in ("http", "https") and bool(parts.hostname) and not any(c.isspace() for c in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValidationError.single(
            "custom_meeting_url", "INVALID_MEETING_URL", "custom_meeting_url must be an http(s) link"
        )
    return url


async def _meet_request(
    session: AsyncSession,
    organizer_id: uuid.UUID,
    auto_create_google_meet: bool,
    custom_meeting_url: str | None,
) -> bool:
    """Is a Google Meet asked for, and can it be made? Both kinds of link at once, or a Meet without
    the organizer's Google connected, are refused with an explanation."""
    if not auto_create_google_meet:
        return False
    if custom_meeting_url:
        raise ValidationError.single(
            "custom_meeting_url",
            "MEETING_URL_CONFLICT",
            "Send either auto_create_google_meet or custom_meeting_url, not both",
        )
    connected = await session.scalar(
        select(CalendarGoogleAccount.id).where(
            CalendarGoogleAccount.user_id == organizer_id,
            CalendarGoogleAccount.status == GoogleAccountStatus.active,
        )
    )
    if connected is None:
        raise ConflictError(
            "A Google Meet link needs the organizer's Google Calendar connected: connect it or send "
            "your own link in custom_meeting_url",
            code="GOOGLE_NOT_CONNECTED",
        )
    return True


async def _lesson(session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID | None) -> uuid.UUID | None:
    """A lesson may be linked only by somebody who can open it; anything else is "not found"."""
    if lesson_id is None:
        return None
    try:
        return (await lessons.get_visible_lesson(session, user, lesson_id)).id
    except NotFoundError as exc:
        raise ValidationError.single("linked_lesson_id", "LESSON_NOT_FOUND", "Lesson not found") from exc


# --------------------------------------------------------------------------- side records


async def attendee_ids(session: AsyncSession, event_id: uuid.UUID) -> list[uuid.UUID]:
    return sorted(
        await session.scalars(
            select(CalendarEventAttendee.user_id).where(CalendarEventAttendee.event_id == event_id)
        ),
        key=str,
    )


def emit(
    session: AsyncSession,
    user: CurrentUser | None,
    event: CalendarEvent,
    event_type: str,
    attendee_ids: list[uuid.UUID],
    **extra: Any,
) -> None:
    emit_event(
        session,
        event_type,
        aggregate_type="calendar_event",
        aggregate_id=event.id,
        actor_id=user.id if user else None,
        organization_id=event.organization_id,
        payload={
            "event_id": event.id,
            "type": event.type.value,
            "version": event.version,
            "organizer_id": event.owner_id,
            "attendee_ids": attendee_ids,
            "start_at": event.start_at,
            "end_at": event.end_at,
            "timezone": event.timezone,
            **extra,
        },
    )


def audit(
    session: AsyncSession, user: CurrentUser | None, event: CalendarEvent, action: str, **details: Any
) -> None:
    """`user` is None when the system itself changes an event (a revoked assignment cancels its slots)."""
    record_action(
        session,
        organization_id=event.organization_id,
        actor_id=user.id if user else None,
        actor_type="user" if user else "system",
        action=action,
        target_type="calendar_event",
        target_id=event.id,
        changes={"version": event.version},
        metadata={"type": event.type.value, **details},
    )


# --------------------------------------------------------------------------- create


async def create_meeting(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    *,
    title: str,
    start_at: datetime,
    end_at: datetime,
    timezone: str | None,
    description: str | None,
    attendee_ids: list[uuid.UUID],
    department_id: uuid.UUID | None,
    linked_lesson_id: uuid.UUID | None,
    auto_create_google_meet: bool,
    custom_meeting_url: str | None,
    idempotency_key: str | None,
) -> tuple[CalendarEvent, bool]:
    """Create a meeting with its attendees. Returns (event, created): a repeated request with the
    same idempotency key returns the event made by the first one and changes nothing."""
    if idempotency_key and (existing := await by_key(session, user, idempotency_key)):
        return existing, False

    start, end = interval(start_at, end_at, settings)
    zone_name = timeutil.zone(timezone or settings.calendar_default_timezone).key
    url = _meeting_url(custom_meeting_url)
    wants_meet = await _meet_request(session, user.id, auto_create_google_meet, url)
    lesson_id = await _lesson(session, user, linked_lesson_id)
    invited = await people.resolve_attendees(
        session,
        user,
        settings,
        attendee_ids=attendee_ids,
        department_id=department_id,
        organizer_id=user.id,
    )

    event = CalendarEvent(
        id=uuid.uuid4(),
        organization_id=user.organization_id,
        owner_id=user.id,
        type=CalendarEventType.internal_meeting,
        status=CalendarEventStatus.confirmed,
        title=_title(title),
        description=_text(description),
        start_at=start,
        end_at=end,
        timezone=zone_name,
        all_day=False,
        is_busy=True,
        lesson_id=lesson_id,
        meeting_url=url,
        version=1,
        idempotency_key=idempotency_key or None,
        # the link is made by Google on the organizer's copy; until then meeting_url stays empty
        conference_state=meet.PENDING if wants_meet else None,
        conference_request_id=meet.new_request_id() if wants_meet else None,
    )
    if existing := await store_new(session, user, event):
        return existing, False
    session.add_all(
        CalendarEventAttendee(
            id=uuid.uuid4(),
            organization_id=user.organization_id,
            event_id=event.id,
            user_id=user_id,
            rsvp_status=RsvpStatus.needs_action,
        )
        for user_id in invited
    )
    await session.flush()
    ids = sorted(invited, key=str)
    emit(session, user, event, "calendar.event_created", ids)
    audit(session, user, event, "calendar.event_created", attendees=len(ids), start_at=start, end_at=end)
    await mail.on_meeting_change(session, event, change="created", settings=settings)
    await google_export.plan(session, event)
    return event, True


async def store_new(session: AsyncSession, user: CurrentUser, event: CalendarEvent) -> CalendarEvent | None:
    """Insert the event. If the same idempotency key arrived twice at once and the other request
    won, nothing is stored and that request's event is returned."""
    try:
        async with session.begin_nested():
            session.add(event)
            await session.flush()
    except IntegrityError:
        existing = await by_key(session, user, event.idempotency_key) if event.idempotency_key else None
        if existing is None:
            raise
        return existing
    return None


async def by_key(session: AsyncSession, user: CurrentUser, key: str) -> CalendarEvent | None:
    return await session.scalar(
        select(CalendarEvent).where(
            CalendarEvent.owner_id == user.id,
            CalendarEvent.organization_id == user.organization_id,
            CalendarEvent.idempotency_key == key,
        )
    )


# --------------------------------------------------------------------------- change and cancel


async def _for_change(
    session: AsyncSession, user: CurrentUser, settings: Settings, event_id: uuid.UUID
) -> CalendarEvent:
    """Lock the event and check that the user may change it.

    Not visible in full -> 404, as if it did not exist. Visible but not the user's to change -> 403:
    an attendee cannot move a meeting for everybody, a deadline or a Google event is read-only.
    """
    event = await session.scalar(
        select(CalendarEvent)
        .where(CalendarEvent.id == event_id, CalendarEvent.organization_id == user.organization_id)
        .with_for_update()
    )
    if event is None:
        raise NotFoundError("Event not found")
    is_attendee = bool(
        await session.scalar(
            select(CalendarEventAttendee.id).where(
                CalendarEventAttendee.event_id == event.id,
                CalendarEventAttendee.user_id == user.id,
                CalendarEventAttendee.organization_id == user.organization_id,
            )
        )
    )
    owner = None if event.owner_id == user.id else await session.get(User, event.owner_id)
    viewer = await access.viewer_of(session, user, owner)
    if access.visibility(viewer, event, is_attendee=is_attendee, settings=settings) != Visibility.full:
        raise NotFoundError("Event not found")
    if event.type not in EDITABLE_TYPES:
        raise ForbiddenError(
            "This event is maintained automatically and cannot be changed", code="EVENT_READ_ONLY"
        )
    if not access.manages(user, event, settings):
        raise ForbiddenError("Only the organizer can change or cancel the meeting")
    return event


async def update_event(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    event_id: uuid.UUID,
    *,
    expected_version: int,
    changes: dict[str, Any],
) -> CalendarEvent:
    """Apply the fields present in `changes`. `expected_version` is the version the client edited:
    if somebody changed the event meanwhile, nothing is applied and the answer is 409."""
    event = await _for_change(session, user, settings, event_id)
    if event.status == CalendarEventStatus.cancelled:
        raise ConflictError("The event is cancelled", code="EVENT_CANCELLED")
    if expected_version != event.version:
        raise ConflictError(
            "The event was changed by somebody else: reload it and repeat",
            code="VERSION_CONFLICT",
            extra={"current_version": event.version},
        )
    is_meeting = event.type == CalendarEventType.internal_meeting
    if not is_meeting and (extra := sorted(set(changes) - SLOT_FIELDS)):
        raise ValidationError(
            "Only the time of a study slot can be changed",
            errors=[{"field": name, "code": "FIELD_NOT_ALLOWED"} for name in extra],
        )

    changed: list[str] = []

    def assign(name: str, value: Any, attribute: str | None = None) -> None:
        if getattr(event, attribute or name) != value:
            setattr(event, attribute or name, value)
            changed.append(name)

    if "start_at" in changes or "end_at" in changes:
        start, end = interval(
            changes.get("start_at", event.start_at), changes.get("end_at", event.end_at), settings
        )
        assign("start_at", start)
        assign("end_at", end)
    if "timezone" in changes:
        assign("timezone", timeutil.zone(changes["timezone"]).key)
    if "title" in changes:
        assign("title", _title(changes["title"]))
    if "description" in changes:
        assign("description", _text(changes["description"]))
    if changes.get("auto_create_google_meet"):
        await _meet_request(session, event.owner_id, True, changes.get("custom_meeting_url"))
        if event.conference_state not in (
            meet.PENDING,
            meet.READY,
        ):  # asking again for one in hand is a no-op
            # a new request (after a failure too): a new id, so Google makes a new conference
            event.conference_state, event.conference_request_id = meet.PENDING, meet.new_request_id()
            event.meeting_url = None
            changed.append("conference")
    elif "custom_meeting_url" in changes:
        url = _meeting_url(changes["custom_meeting_url"])
        replaces_meet = event.conference_state == meet.PENDING or (
            event.conference_state == meet.READY and url != event.meeting_url
        )
        if replaces_meet:
            # the organizer's own link (or none) replaces the Meet; it leaves the Google copy too
            event.conference_state, event.conference_request_id = meet.REMOVED, None
            changed.append("conference")
        elif event.conference_state == meet.FAILED and url:
            event.conference_state = None
        assign("custom_meeting_url", url, "meeting_url")
    if "linked_lesson_id" in changes:
        assign("linked_lesson_id", await _lesson(session, user, changes["linked_lesson_id"]), "lesson_id")

    before = set(await attendee_ids(session, event.id)) if is_meeting else set()
    after = before
    if "attendee_ids" in changes or "department_id" in changes:
        # attendee_ids replaces the list; a department alone is added to the people already invited
        base = changes["attendee_ids"] if "attendee_ids" in changes else list(before)
        after = await people.resolve_attendees(
            session,
            user,
            settings,
            attendee_ids=base,
            department_id=changes.get("department_id"),
            organizer_id=event.owner_id,
        )
    added, removed = after - before, before - after
    if added or removed:
        changed.append("attendees")
    if not changed:
        return event  # nothing new: no version, no notifications

    time_changed = "start_at" in changed or "end_at" in changed
    if removed:
        await session.execute(
            delete(CalendarEventAttendee).where(
                CalendarEventAttendee.event_id == event.id, CalendarEventAttendee.user_id.in_(removed)
            )
        )
    if time_changed and is_meeting:
        # answers were given for another time: everybody is asked again
        await session.execute(
            update(CalendarEventAttendee)
            .where(
                CalendarEventAttendee.event_id == event.id,
                CalendarEventAttendee.rsvp_status != RsvpStatus.needs_action,
            )
            .values(rsvp_status=RsvpStatus.needs_action, responded_at=None, updated_at=utcnow())
        )
    session.add_all(
        CalendarEventAttendee(
            id=uuid.uuid4(),
            organization_id=event.organization_id,
            event_id=event.id,
            user_id=user_id,
            rsvp_status=RsvpStatus.needs_action,
        )
        for user_id in added
    )
    event.version += 1
    await session.flush()
    emit(
        session,
        user,
        event,
        "calendar.event_updated",
        sorted(after, key=str),
        changed=changed,
        time_changed=time_changed,
        added_attendee_ids=sorted(added, key=str),
        removed_attendee_ids=sorted(removed, key=str),
    )
    audit(
        session,
        user,
        event,
        "calendar.event_updated",
        changed=changed,
        attendees_added=len(added),
        attendees_removed=len(removed),
    )
    await mail.on_meeting_change(
        session,
        event,
        change="updated",
        content_changed=any(name != "attendees" for name in changed),
        added=added,
        removed=removed,
        settings=settings,
    )
    await google_export.plan(session, event)
    return event


async def cancel_event(
    session: AsyncSession, user: CurrentUser, settings: Settings, event_id: uuid.UUID
) -> None:
    """Cancel a meeting (or the owner's study slot). The event stays stored as cancelled so that
    mail and Google can be told; cancelling it again does nothing."""
    event = await _for_change(session, user, settings, event_id)
    if event.status == CalendarEventStatus.cancelled:
        return
    event.status = CalendarEventStatus.cancelled
    event.version += 1
    await session.flush()
    ids = await attendee_ids(session, event.id)
    emit(session, user, event, "calendar.event_cancelled", ids)
    audit(session, user, event, "calendar.event_cancelled", attendees=len(ids))
    await mail.on_meeting_change(session, event, change="cancelled", settings=settings)
    await google_export.plan(session, event)


# --------------------------------------------------------------------------- RSVP


async def respond(
    session: AsyncSession, user: CurrentUser, settings: Settings, event_id: uuid.UUID, answer: RsvpStatus
) -> CalendarEvent:
    """The caller's answer to a meeting invitation. Only the invited person changes only their own
    answer; the meeting itself (time, attendees) is untouched and its version does not change.
    Giving the same answer again changes nothing."""
    event = await session.scalar(
        select(CalendarEvent).where(
            CalendarEvent.id == event_id, CalendarEvent.organization_id == user.organization_id
        )
    )
    if event is None:
        raise NotFoundError("Event not found")
    attendee = await session.scalar(
        select(CalendarEventAttendee)
        .where(
            CalendarEventAttendee.event_id == event.id,
            CalendarEventAttendee.user_id == user.id,
            CalendarEventAttendee.organization_id == user.organization_id,
        )
        .with_for_update()
    )
    owner = None if event.owner_id == user.id else await session.get(User, event.owner_id)
    viewer = await access.viewer_of(session, user, owner)
    if (
        access.visibility(viewer, event, is_attendee=attendee is not None, settings=settings)
        != Visibility.full
    ):
        raise NotFoundError("Event not found")
    if attendee is None or event.type != CalendarEventType.internal_meeting:
        raise ForbiddenError("Only an invited colleague answers an invitation", code="NOT_AN_ATTENDEE")
    if event.status == CalendarEventStatus.cancelled:
        raise ConflictError("The event is cancelled", code="EVENT_CANCELLED")
    if attendee.rsvp_status == answer:
        return event
    previous = attendee.rsvp_status
    attendee.rsvp_status = answer
    attendee.responded_at = utcnow()
    await session.flush()
    emit_event(
        session,
        "calendar.rsvp_changed",
        aggregate_type="calendar_event",
        aggregate_id=event.id,
        actor_id=user.id,
        organization_id=event.organization_id,
        payload={
            "event_id": event.id,
            "user_id": user.id,
            "organizer_id": event.owner_id,
            "rsvp_status": answer.value,
            "previous": previous.value,
            "version": event.version,
        },
    )
    record_action(
        session,
        organization_id=event.organization_id,
        actor_id=user.id,
        action="calendar.rsvp_changed",
        target_type="calendar_event",
        target_id=event.id,
        changes={"status": {"before": previous.value, "after": answer.value}},
    )
    # a declined meeting leaves the person's Google calendar, an accepted one comes back
    await google_export.plan(session, event)
    return event
