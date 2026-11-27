"""Writing internal meetings and study slots to the participants' Google calendars.

The model is the one chosen in docs/CALENDAR_GOOGLE_SYNC.md: every participant with a connected
Google calendar gets a private copy of their own - no attendees, `sendUpdates=none`, so Google
mails nobody and no invitation can duplicate it. The copy carries `edtech_event_id`, which the
import recognises and skips: what the platform writes never comes back as a "Google event".

State is kept per (participant, event) in `calendar_google_exports`: what should be in Google
(`wanted`, `wanted_version`) and what was last written (`exported`, `exported_version`). A change of a
meeting only updates these rows in its own transaction (`plan`); the worker brings Google in line
(`process_exports`). That makes every step repeatable:

- the Google id of a copy is derived from (event, participant), so a repeated insert finds the copy
  instead of creating a second one;
- deleting what is already gone counts as success;
- a change that arrives while a copy is being written leaves the row dirty and is written next.

Who gets a copy: the organizer and the invited who have not declined (meetings), the owner (study
slots). Lesson deadlines and Google's own events are never exported. Cancelled meetings and slots
are removed from Google. Disconnecting Google stops all of it; copies written earlier stay in Google.
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.base import CalendarEventStatus, CalendarEventType, GoogleAccountStatus, RsvpStatus, utcnow
from app.db.models import (
    CalendarEvent,
    CalendarEventAttendee,
    CalendarGoogleAccount,
    CalendarGoogleExport,
    Lesson,
)
from app.domains.calendar import google, google_accounts, meet, timeutil

logger = logging.getLogger("app.calendar.google_export")

EXPORTED_TYPES = (CalendarEventType.internal_meeting, CalendarEventType.study_slot)
LEASE = timedelta(minutes=5)


def google_event_id(event_id: uuid.UUID, user_id: uuid.UUID) -> str:
    """Google accepts 5-1024 characters of base32hex (a-v, 0-9); hex digits are a subset."""
    return "edt" + hashlib.sha256(f"{event_id}:{user_id}".encode()).hexdigest()[:40]


DIRTY = or_(
    and_(
        CalendarGoogleExport.wanted.is_(True),
        or_(
            CalendarGoogleExport.exported.is_(False),
            CalendarGoogleExport.exported_version.is_(None),
            CalendarGoogleExport.exported_version < CalendarGoogleExport.wanted_version,
        ),
    ),
    and_(CalendarGoogleExport.wanted.is_(False), CalendarGoogleExport.exported.is_(True)),
)


# --------------------------------------------------------------------------- planning (same transaction)


async def _participants(session: AsyncSession, event: CalendarEvent) -> set[uuid.UUID]:
    if event.type not in EXPORTED_TYPES or event.status != CalendarEventStatus.confirmed:
        return set()
    people = {event.owner_id}
    if event.type == CalendarEventType.internal_meeting:
        people |= set(
            await session.scalars(
                select(CalendarEventAttendee.user_id).where(
                    CalendarEventAttendee.event_id == event.id,
                    CalendarEventAttendee.rsvp_status != RsvpStatus.declined,
                )
            )
        )
    return people


async def plan(session: AsyncSession, event: CalendarEvent) -> int:
    """Record what Google should hold for this event, for every participant with a connected
    calendar. Called in the transaction that changed the event. Returns how many rows were touched."""
    if event.type not in EXPORTED_TYPES:
        return 0
    wanted_users = await _participants(session, event)
    existing = {
        row.user_id: row
        for row in await session.scalars(
            select(CalendarGoogleExport).where(CalendarGoogleExport.event_id == event.id).with_for_update()
        )
    }
    accounts = (
        {
            account.user_id: account
            for account in await session.scalars(
                select(CalendarGoogleAccount).where(
                    CalendarGoogleAccount.organization_id == event.organization_id,
                    CalendarGoogleAccount.user_id.in_(wanted_users),
                    CalendarGoogleAccount.status == GoogleAccountStatus.active,
                )
            )
        }
        if wanted_users
        else {}
    )
    now = utcnow()
    touched = 0
    for user_id, account in accounts.items():
        stmt = pg_insert(CalendarGoogleExport).values(
            id=uuid.uuid4(),
            organization_id=event.organization_id,
            account_id=account.id,
            user_id=user_id,
            event_id=event.id,
            google_event_id=google_event_id(event.id, user_id),
            wanted=True,
            wanted_version=event.version,
            exported=False,
            attempts=0,
            available_at=now,
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[CalendarGoogleExport.account_id, CalendarGoogleExport.google_event_id],
                set_={
                    "wanted": True,
                    "wanted_version": event.version,
                    "event_id": event.id,
                    "attempts": 0,
                    "available_at": now,
                    "updated_at": now,
                },
            )
        )
        touched += 1
    for user_id, row in existing.items():
        if user_id in accounts:
            continue
        if row.exported:
            row.wanted, row.available_at, row.attempts = False, now, 0  # remove the copy from Google
        else:
            await session.delete(row)
        touched += 1
    return touched


async def backfill(session: AsyncSession, account: CalendarGoogleAccount) -> int:
    """A calendar was (re)connected: plan copies of the user's upcoming meetings and study slots."""
    now = utcnow()
    upcoming = (
        CalendarEvent.organization_id == account.organization_id,
        CalendarEvent.type.in_(EXPORTED_TYPES),
        CalendarEvent.status == CalendarEventStatus.confirmed,
        CalendarEvent.end_at > now,
    )
    own = select(CalendarEvent).where(CalendarEvent.owner_id == account.user_id, *upcoming)
    invited = (
        select(CalendarEvent)
        .join(CalendarEventAttendee, CalendarEventAttendee.event_id == CalendarEvent.id)
        .where(
            CalendarEventAttendee.user_id == account.user_id,
            CalendarEventAttendee.rsvp_status != RsvpStatus.declined,
            *upcoming,
        )
    )
    seen: set[uuid.UUID] = set()
    for stmt in (own, invited):
        for event in await session.scalars(stmt.order_by(CalendarEvent.start_at).limit(1000)):
            if event.id not in seen:
                seen.add(event.id)
                await plan(session, event)
    return len(seen)


# --------------------------------------------------------------------------- the copy


async def build_body(
    session: AsyncSession, event: CalendarEvent, user_id: uuid.UUID, settings: Settings
) -> dict[str, Any]:
    from app.domains.calendar import learning, mail  # noqa: PLC0415 - avoids an import cycle

    zone = timeutil.zone(event.timezone)
    link = mail.calendar_url(event.id, settings)
    lines = [event.description or ""]
    if event.meeting_url:
        lines.append(f"Ссылка на созвон: {event.meeting_url}")
    if event.type == CalendarEventType.study_slot and event.lesson_id:
        lesson = await session.get(Lesson, event.lesson_id)
        base = settings.public_base_url.rstrip("/")
        lines.append(f"Открыть урок: {base}{learning.player_url(event.lesson_id)}")
        title = f"Обучение: {lesson.title if lesson else event.title}"
    else:
        title = event.title
    lines.append(f"Открыть в календаре платформы: {link}")
    body: dict[str, Any] = {
        "summary": title[:1024],
        "description": "\n\n".join(line for line in lines if line).strip(),
        "start": {"dateTime": event.start_at.astimezone(zone).isoformat(), "timeZone": zone.key},
        "end": {"dateTime": event.end_at.astimezone(zone).isoformat(), "timeZone": zone.key},
        "status": "confirmed",
        "transparency": "opaque",
        "extendedProperties": {
            "private": {
                "edtech_event_id": str(event.id),
                "edtech_version": str(event.version),
                "edtech_type": event.type.value,
            }
        },
    }
    if event.meeting_url:
        body["location"] = event.meeting_url
    if link.startswith(("https://", "http://")):
        body["source"] = {"title": "EdTech LMS", "url": link}
    return body


# --------------------------------------------------------------------------- worker


@dataclass(frozen=True, slots=True)
class Claimed:
    id: uuid.UUID
    user_id: uuid.UUID
    account_id: uuid.UUID
    event_id: uuid.UUID | None
    google_event_id: str
    wanted: bool
    exported: bool
    attempts: int


async def _with_token(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, row: Claimed, call: Any
) -> Any:
    for attempt in (1, 2):
        token = await google_accounts.access_token(sessionmaker, settings, row.user_id)
        try:
            return await call(token)
        except google.GoogleAuthExpiredError:
            if attempt == 2:
                raise
            await google_accounts.expire_access_token(sessionmaker, row.account_id)
    raise AssertionError("unreachable")


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 4 ** max(attempts - 1, 0), 6 * 3600))


async def _export_one(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, row: Claimed
) -> None:
    async with sessionmaker() as session:
        event = await session.get(CalendarEvent, row.event_id) if row.event_id else None
        present = row.wanted and event is not None and event.status == CalendarEventStatus.confirmed
        body = await build_body(session, event, row.user_id, settings) if present and event else None
        version = event.version if event else None
        conference_version = 0
        conference = (event.conference_state, event.conference_request_id) if event else (None, None)
        if body is not None and event is not None:
            extra, conference_version = meet.body_part(event, row.user_id)
            body.update(extra)
    written: dict[str, Any] | None = None

    outcome: dict[str, Any] = {}
    error: str | None = None
    retry_after: timedelta | None = None
    try:
        if body is not None:

            async def write(token: str) -> dict[str, Any] | None:
                full = {"id": row.google_event_id, **body}
                if not row.exported and (
                    result := await google.insert_event(
                        settings, token, full, conference_version=conference_version
                    )
                ):
                    return result
                result = await google.update_event(
                    settings, token, row.google_event_id, body, conference_version=conference_version
                )
                if result is None:
                    # unknown to Google although we wrote it once: create it again
                    result = await google.insert_event(
                        settings, token, full, conference_version=conference_version
                    )
                return result

            written = await _with_token(sessionmaker, settings, row, write)
            outcome = {"exported": True, "exported_version": version}
        else:
            await _with_token(
                sessionmaker,
                settings,
                row,
                lambda token: google.delete_event(settings, token, row.google_event_id),
            )
            outcome = {"exported": False}
    except google_accounts.GoogleNotConnectedError:
        outcome = {"drop": True}
    except google_accounts.GoogleReconnectRequiredError:
        error, retry_after = "reconnect_required", timedelta(hours=1)
    except google.GoogleAccessLostError:
        error, retry_after = "access_lost", timedelta(hours=1)
        async with sessionmaker() as session, session.begin():
            await google_accounts.mark_reconnect_required(session, row.account_id, "access_lost")
    except google.GoogleError as exc:
        error, retry_after = exc.code.lower()[:64], _backoff(row.attempts + 1)
    except Exception:
        logger.exception("google export %s failed", row.id)
        error, retry_after = "internal_error", _backoff(row.attempts + 1)

    async with sessionmaker() as session, session.begin():
        current = await session.get(CalendarGoogleExport, row.id, with_for_update=True)
        if current is None:
            return
        if outcome.get("drop"):
            await session.delete(current)
            return
        now = utcnow()
        if error is None:
            current.exported = outcome["exported"]
            if "exported_version" in outcome:
                current.exported_version = outcome["exported_version"]
            current.attempts, current.last_error, current.available_at = 0, None, now
            current.exported_at = now
            if not current.wanted and not current.exported:
                await session.delete(current)  # nothing left to keep track of
        else:
            current.attempts += 1
            current.last_error = error
            current.available_at = now + (retry_after or _backoff(current.attempts))
    if error is None and conference_version and row.event_id is not None:
        # the organizer's copy carried a Meet request (or its removal): act on Google's answer
        await meet.after_write(sessionmaker, settings, row.event_id, conference[1], conference[0], written)


async def process_exports(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings | None = None, limit: int = 20
) -> int:
    """Worker: bring Google in line for up to `limit` changed copies. Returns how many were handled."""
    settings = settings or get_settings()
    now = utcnow()
    async with sessionmaker() as session, session.begin():
        # rows whose event is gone and that never reached Google need nothing
        await session.execute(
            delete(CalendarGoogleExport).where(
                CalendarGoogleExport.event_id.is_(None), CalendarGoogleExport.exported.is_(False)
            )
        )
        rows = list(
            await session.scalars(
                select(CalendarGoogleExport)
                .where(
                    or_(
                        DIRTY,
                        and_(
                            CalendarGoogleExport.event_id.is_(None), CalendarGoogleExport.exported.is_(True)
                        ),
                    ),
                    CalendarGoogleExport.available_at <= now,
                )
                .order_by(CalendarGoogleExport.available_at, CalendarGoogleExport.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        claimed = []
        for row in rows:
            row.available_at = now + LEASE  # nobody else takes it while it is being written
            claimed.append(
                Claimed(
                    id=row.id,
                    user_id=row.user_id,
                    account_id=row.account_id,
                    event_id=row.event_id,
                    google_event_id=row.google_event_id,
                    wanted=row.wanted and row.event_id is not None,
                    exported=row.exported,
                    attempts=row.attempts,
                )
            )
    for row in claimed:
        await _export_one(sessionmaker, settings, row)
    return len(claimed)
