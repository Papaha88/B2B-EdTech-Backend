"""E-mail about internal meetings: invitations, updates and cancellations with an .ics file, and
reminders before the start.

Everything goes through the existing e-mail queue (`email_tasks`, retries on SMTP failures), written
in the same transaction as the change of the meeting. Every message has a deduplication key, so
repeating the same work never sends a second letter:

- a change message: one per meeting version and recipient;
- a reminder: one per meeting start time and recipient - a moved meeting gets a new reminder,
  the old one is never sent.

A reminder is checked again right before sending: if the meeting was cancelled or moved, or the
recipient declined, it is dropped.
"""

import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.core.events import emit_event
from app.db.base import (
    CalendarEventStatus,
    CalendarEventType,
    EmailStatus,
    GoogleAccountStatus,
    RsvpStatus,
    UserStatus,
    utcnow,
)
from app.db.models import CalendarEvent, CalendarEventAttendee, CalendarGoogleAccount, EmailTask, User
from app.domains.calendar import ics, timeutil

MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def uid(event_id: uuid.UUID, settings: Settings | None = None) -> str:
    return f"{event_id}@{(settings or get_settings()).calendar_ics_domain}"


def when(start: datetime, end: datetime, zone_name: str) -> str:
    """'26 октября 2026, 10:00–11:00 (Europe/Moscow)' in the meeting's own zone."""
    try:
        zone = ZoneInfo(zone_name)
    except Exception:  # noqa: BLE001 - a stored zone is valid; fall back rather than fail a letter
        zone = ZoneInfo("UTC")
    first, last = start.astimezone(zone), end.astimezone(zone)

    def day(value: datetime) -> str:
        return f"{value.day} {MONTHS[value.month - 1]} {value.year}"

    if first.date() == last.date():
        return f"{day(first)}, {first:%H:%M}–{last:%H:%M} ({zone.key})"
    return f"{day(first)}, {first:%H:%M} – {day(last)}, {last:%H:%M} ({zone.key})"


def calendar_url(event_id: uuid.UUID, settings: Settings) -> str:
    return f"{settings.public_base_url.rstrip('/')}/calendar?event={event_id}"


async def _people(
    session: AsyncSession, event: CalendarEvent
) -> tuple[User | None, list[tuple[User, CalendarEventAttendee]]]:
    organizer = await session.get(User, event.owner_id)
    rows = await session.execute(
        select(User, CalendarEventAttendee)
        .join(CalendarEventAttendee, CalendarEventAttendee.user_id == User.id)
        .where(CalendarEventAttendee.event_id == event.id, User.organization_id == event.organization_id)
        .order_by(User.last_name, User.first_name, User.id)
    )
    return organizer, [(user, attendee) for user, attendee in rows]


def _values(event: CalendarEvent, organizer: User | None, settings: Settings) -> dict[str, Any]:
    return {
        "title": event.title,
        "when": when(event.start_at, event.end_at, event.timezone),
        "organizer_name": organizer.full_name if organizer else "Организатор",
        "meeting_url": event.meeting_url
        or (
            "ссылка Google Meet создаётся и придёт отдельным письмом"
            if event.conference_state == "pending"
            else "не указана"
        ),
        "description": event.description or "—",
        "calendar_url": calendar_url(event.id, settings),
    }


async def _enqueue(
    session: AsyncSession,
    event: CalendarEvent,
    recipient: User,
    template: str,
    values: dict[str, Any],
    dedup_key: str,
    *,
    calendar: dict[str, str] | None = None,
    guard: dict[str, str] | None = None,
) -> bool:
    payload: dict[str, Any] = {
        "values": values,
        "template_snapshot": {"subject": None, "body_text": None, "body_html": None, "version": 0},
    }
    if calendar:
        payload["calendar"] = calendar
    if guard:
        payload["guard"] = guard
    task_id = uuid.uuid4()
    inserted = await session.scalar(
        pg_insert(EmailTask)
        .values(
            id=task_id,
            organization_id=event.organization_id,
            recipient_email=recipient.email,
            template=template,
            payload=payload,
            status=EmailStatus.pending,
            attempts=0,
            next_attempt_at=utcnow(),
            dedup_key=dedup_key,
        )
        .on_conflict_do_nothing(
            index_elements=[EmailTask.dedup_key], index_where=EmailTask.dedup_key.is_not(None)
        )
        .returning(EmailTask.id)
    )
    if inserted is None:
        return False
    emit_event(
        session,
        "notification.requested",
        aggregate_type="email_task",
        aggregate_id=task_id,
        organization_id=event.organization_id,
        payload={"email_task_id": task_id, "template": template},
    )
    return True


async def on_meeting_change(
    session: AsyncSession,
    event: CalendarEvent,
    *,
    change: str,
    content_changed: bool = True,
    added: set[uuid.UUID] | frozenset[uuid.UUID] = frozenset(),
    removed: set[uuid.UUID] | frozenset[uuid.UUID] = frozenset(),
    settings: Settings | None = None,
) -> int:
    """Queue the letters a change of an internal meeting calls for. `change` is created | updated |
    cancelled. Returns how many letters were queued.

    - created: an invitation to every attendee;
    - updated: removed attendees get a cancellation; added ones an invitation; the rest an update,
      but only if something besides the attendee list changed;
    - cancelled: a cancellation to every attendee.
    The organizer gets no letter about their own change.
    """
    if event.type != CalendarEventType.internal_meeting:
        return 0
    settings = settings or get_settings()
    organizer, attendees = await _people(session, event)
    removed_users = (
        list(
            await session.scalars(
                select(User).where(User.id.in_(removed), User.organization_id == event.organization_id)
            )
        )
        if removed
        else []
    )
    sequence = max(event.version - 1, 0)
    values = _values(event, organizer, settings)
    organizer_person = ics.Person(
        name=organizer.full_name if organizer else "Организатор",
        email=organizer.email if organizer else settings.smtp_sender_email,
    )
    guests = [ics.Person(u.full_name, u.email, a.rsvp_status.value) for u, a in attendees]

    def calendar(method: str, people: list[ics.Person]) -> dict[str, str]:
        text = ics.build(
            ics.Invitation(
                uid=uid(event.id, settings),
                sequence=sequence,
                method=method,  # type: ignore[arg-type]
                start_at=event.start_at,
                end_at=event.end_at,
                title=event.title,
                organizer=organizer_person,
                attendees=people,
                description=event.description,
                meeting_url=event.meeting_url,
            )
        )
        return {"method": method, "ics": text}

    # people whose Google calendar the platform writes to directly get no .ics: an invitation on
    # top of the copy would show the meeting twice in Google
    recipients = {u.id for u, _ in attendees} | {u.id for u in removed_users}
    direct = (
        set(
            await session.scalars(
                select(CalendarGoogleAccount.user_id).where(
                    CalendarGoogleAccount.user_id.in_(recipients),
                    CalendarGoogleAccount.status == GoogleAccountStatus.active,
                )
            )
        )
        if recipients
        else set()
    )
    key = f"calendar:{event.id}:v{event.version}"

    async def send(user: User, template: str, ics_part: dict[str, str], *, gone: bool = False) -> int:
        if user.id in direct:
            note = (
                "Копия встречи удалена из вашего Google-календаря."
                if gone
                else "Встреча добавлена в ваш Google-календарь."
            )
            return await _enqueue(
                session, event, user, template, {**values, "calendar_note": note}, f"{key}:{user.id}"
            )
        note = "" if gone else "Файл приглашения — во вложении: его можно добавить в любой календарь."
        return await _enqueue(
            session,
            event,
            user,
            template,
            {**values, "calendar_note": note},
            f"{key}:{user.id}",
            calendar=ics_part,
        )

    queued = 0
    active = [(u, a) for u, a in attendees if u.status == UserStatus.active]
    if change == "cancelled":
        cancel = calendar("CANCEL", guests)
        for user, _ in active:
            queued += await send(user, "calendar_cancel", cancel, gone=True)
        return queued
    for user in removed_users:
        if user.status != UserStatus.active:
            continue
        person = ics.Person(user.full_name, user.email)
        queued += await send(user, "calendar_cancel", calendar("CANCEL", [person]), gone=True)
    request = calendar("REQUEST", guests)
    for user, _ in active:
        if change == "created" or user.id in added:
            queued += await send(user, "calendar_invite", request)
        elif content_changed:
            queued += await send(user, "calendar_update", request)
    return queued
    for user in removed_users:
        if user.status != UserStatus.active:
            continue
        person = ics.Person(user.full_name, user.email)
        queued += await _enqueue(
            session,
            event,
            user,
            "calendar_cancel",
            values,
            f"{key}:{user.id}",
            calendar=calendar("CANCEL", [person]),
        )
    request = calendar("REQUEST", guests)
    for user, _ in active:
        if change == "created" or user.id in added:
            queued += await _enqueue(
                session, event, user, "calendar_invite", values, f"{key}:{user.id}", calendar=request
            )
        elif content_changed:
            queued += await _enqueue(
                session, event, user, "calendar_update", values, f"{key}:{user.id}", calendar=request
            )
    return queued


# --------------------------------------------------------------------------- reminders


async def schedule_reminders(sessionmaker: async_sessionmaker[AsyncSession], settings: Settings) -> int:
    """Worker: queue a reminder for meetings starting within CALENDAR_REMINDER_MINUTES, to the
    organizer and to every attendee who has not declined. Meetings that already started are skipped."""
    minutes = settings.calendar_reminder_minutes
    if minutes <= 0:
        return 0
    now = utcnow()
    queued = 0
    async with sessionmaker() as session, session.begin():
        meetings = list(
            await session.scalars(
                select(CalendarEvent)
                .where(
                    CalendarEvent.type == CalendarEventType.internal_meeting,
                    CalendarEvent.status == CalendarEventStatus.confirmed,
                    CalendarEvent.start_at > now,
                    CalendarEvent.start_at <= now + timedelta(minutes=minutes),
                )
                .order_by(CalendarEvent.start_at)
                .limit(500)
            )
        )
        for event in meetings:
            organizer, attendees = await _people(session, event)
            recipients = [organizer] if organizer is not None else []
            recipients += [u for u, a in attendees if a.rsvp_status != RsvpStatus.declined]
            values = {
                **_values(event, organizer, settings),
                "minutes": max(round((event.start_at - now).total_seconds() / 60), 1),
                "start_time": event.start_at.astimezone(timeutil.zone(event.timezone)).strftime("%H:%M"),
            }
            start = event.start_at.isoformat()
            for user in recipients:
                if user.status != UserStatus.active:
                    continue
                queued += await _enqueue(
                    session,
                    event,
                    user,
                    "calendar_reminder",
                    values,
                    f"calendar-reminder:{event.id}:{start}:{user.id}",
                    guard={"event_id": str(event.id), "start_at": start, "user_id": str(user.id)},
                )
    return queued


async def is_stale(session: AsyncSession, guard: dict[str, Any]) -> bool:
    """Right before sending a reminder: is it still true? The meeting exists, is not cancelled, starts
    at the same time and has not started; the recipient is the organizer or has not declined."""
    try:
        event_id, user_id = uuid.UUID(guard["event_id"]), uuid.UUID(guard["user_id"])
        start = datetime.fromisoformat(guard["start_at"])
    except KeyError, TypeError, ValueError:
        return True
    event = await session.get(CalendarEvent, event_id)
    if (
        event is None
        or event.status != CalendarEventStatus.confirmed
        or event.start_at != start
        or event.start_at <= utcnow()
    ):
        return True
    if event.owner_id == user_id:
        return False
    answer = await session.scalar(
        select(CalendarEventAttendee.rsvp_status).where(
            CalendarEventAttendee.event_id == event_id, CalendarEventAttendee.user_id == user_id
        )
    )
    return answer is None or answer == RsvpStatus.declined
