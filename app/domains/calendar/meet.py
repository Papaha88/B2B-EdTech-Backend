"""Google Meet for internal meetings.

A Meet link can only be made by Google inside a Google calendar event, so it is requested on the
organizer's own copy (see google_export): the copy is written with `conferenceDataVersion=1` and a
`createRequest` whose `requestId` is stored with the meeting and never changes - repeating the
write after a failure gives back the same conference instead of a second one.

States of `CalendarEvent.conference_state`:

- pending  - requested, no link yet (Google may answer "pending": the worker asks again);
- ready    - the link is in `meeting_url`; the meeting got a new version, so attendees receive an
             update letter and their Google copies carry the link;
- failed   - Google refused or did not answer in GOOGLE_MEET_TIMEOUT_SECONDS; the organizer can send
             their own link or ask again;
- removed  - replaced by the organizer's own link; the conference is taken off the organizer's
             copy on its next write, then the state is cleared.
"""

import logging
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.base import CalendarEventStatus, GoogleAccountStatus, utcnow
from app.db.models import CalendarEvent, CalendarGoogleAccount, CalendarGoogleExport
from app.domains.calendar import google, google_accounts

logger = logging.getLogger("app.calendar.meet")

PENDING, READY, FAILED, REMOVED = "pending", "ready", "failed", "removed"


def new_request_id() -> str:
    return uuid.uuid4().hex


def body_part(event: CalendarEvent, user_id: uuid.UUID) -> tuple[dict[str, Any], int]:
    """What the organizer's copy needs: (extra body fields, conferenceDataVersion)."""
    if user_id != event.owner_id:
        return {}, 0
    if event.conference_state == PENDING and event.conference_request_id:
        return {
            "conferenceData": {
                "createRequest": {
                    "requestId": event.conference_request_id,
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            }
        }, 1
    if event.conference_state == REMOVED:
        return {}, 1  # version 1 with no conferenceData takes the conference off the copy
    return {}, 0  # 0 keeps whatever conference the copy already has


def video_link(google_event: dict[str, Any]) -> str | None:
    conference = google_event.get("conferenceData") or {}
    for point in conference.get("entryPoints") or []:
        uri = point.get("uri") if isinstance(point, dict) else None
        if point.get("entryPointType") == "video" and isinstance(uri, str) and uri.startswith("https://"):
            return uri[:2000]
    link = google_event.get("hangoutLink")
    return link[:2000] if isinstance(link, str) and link.startswith("https://") else None


def status_of(google_event: dict[str, Any]) -> str:
    """success | pending | failure | none, from Google's copy of the event."""
    request = (google_event.get("conferenceData") or {}).get("createRequest") or {}
    code = (request.get("status") or {}).get("statusCode")
    if code in ("success", "pending", "failure"):
        return code
    return "success" if video_link(google_event) else "none"


async def after_write(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    event_id: uuid.UUID,
    request_id: str | None,
    state: str | None,
    google_event: dict[str, Any] | None,
) -> None:
    """The organizer's copy was written: act on what Google said about the conference."""
    if state == REMOVED:
        async with sessionmaker() as session, session.begin():
            event = await session.get(CalendarEvent, event_id, with_for_update=True)
            if event is not None and event.conference_state == REMOVED:
                event.conference_state, event.conference_request_id = None, None
        return
    if state != PENDING or google_event is None:
        return
    status = status_of(google_event)
    if status == "success":
        await finish(sessionmaker, settings, event_id, request_id, video_link(google_event))
    elif status == "failure":
        await finish(sessionmaker, settings, event_id, request_id, None, reason="google_refused")
    # pending / not processed yet: poll() asks again


async def finish(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    event_id: uuid.UUID,
    request_id: str | None,
    link: str | None,
    *,
    reason: str | None = None,
) -> bool:
    """Store the outcome, unless the organizer has changed their mind meanwhile (another request,
    their own link). A link is a change of the meeting: new version, letters, Google copies."""
    from app.domains.calendar import google_export, mail, meetings  # noqa: PLC0415 - they import this module

    async with sessionmaker() as session, session.begin():
        event = await session.get(CalendarEvent, event_id, with_for_update=True)
        if (
            event is None
            or event.conference_state != PENDING
            or event.conference_request_id != request_id
            or event.status != CalendarEventStatus.confirmed
        ):
            return False
        if link is None:
            event.conference_state = FAILED
            meetings.audit(session, None, event, "calendar.meet_failed", reason=reason or "no_link")
            return True
        event.conference_state = READY
        event.meeting_url = link
        event.version += 1
        await session.flush()
        attendees = await meetings.attendee_ids(session, event.id)
        meetings.emit(
            session,
            None,
            event,
            "calendar.event_updated",
            attendees,
            changed=["meeting_url"],
            time_changed=False,
            added_attendee_ids=[],
            removed_attendee_ids=[],
        )
        meetings.audit(session, None, event, "calendar.meet_ready")
        await mail.on_meeting_change(session, event, change="updated", settings=settings)
        await google_export.plan(session, event)
    return True


async def poll(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings | None = None, limit: int = 20
) -> int:
    """Worker: ask Google about conferences that were still pending, give up after the timeout."""
    settings = settings or get_settings()
    timeout = utcnow() - timedelta(seconds=settings.google_meet_timeout_seconds)
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                select(
                    CalendarEvent.id,
                    CalendarEvent.owner_id,
                    CalendarEvent.conference_request_id,
                    CalendarEvent.updated_at,
                    CalendarGoogleExport.google_event_id,
                    CalendarGoogleExport.exported,
                    CalendarGoogleAccount.status,
                )
                .outerjoin(
                    CalendarGoogleExport,
                    (CalendarGoogleExport.event_id == CalendarEvent.id)
                    & (CalendarGoogleExport.user_id == CalendarEvent.owner_id),
                )
                .outerjoin(CalendarGoogleAccount, CalendarGoogleAccount.user_id == CalendarEvent.owner_id)
                .where(
                    CalendarEvent.conference_state == PENDING,
                    CalendarEvent.status == CalendarEventStatus.confirmed,
                )
                .order_by(CalendarEvent.updated_at)
                .limit(limit)
            )
        ).all()
    handled = 0
    for event_id, owner_id, request_id, updated_at, google_id, exported, account_status in rows:
        if account_status != GoogleAccountStatus.active:
            # the organizer disconnected Google (or has to reconnect): no Meet can be made now
            handled += await finish(
                sessionmaker, settings, event_id, request_id, None, reason="google_not_connected"
            )
            continue
        if not exported or google_id is None:
            if updated_at < timeout:
                handled += await finish(sessionmaker, settings, event_id, request_id, None, reason="timeout")
            continue  # the copy is not written yet: the export worker will get there
        try:
            token = await google_accounts.access_token(sessionmaker, settings, owner_id)
            google_event = await google.get_event(settings, token, google_id)
        except (
            google.GoogleError,
            google_accounts.GoogleNotConnectedError,
            google_accounts.GoogleReconnectRequiredError,
        ):
            continue
        status = status_of(google_event or {})
        if status == "success":
            handled += await finish(
                sessionmaker, settings, event_id, request_id, video_link(google_event or {})
            )
        elif status == "failure":
            handled += await finish(
                sessionmaker, settings, event_id, request_id, None, reason="google_refused"
            )
        elif updated_at < timeout:
            handled += await finish(sessionmaker, settings, event_id, request_id, None, reason="timeout")
    return handled
