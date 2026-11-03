"""Corporate calendar endpoints (docs/AGENTS.md §24)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from litestar import Controller, delete, get, patch, post
from litestar.di import Provide
from litestar.params import Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.calendar_dtos import (
    CalendarEventListResponse,
    CalendarEventResponse,
    CalendarLessonListResponse,
    CalendarPeopleResponse,
    CreateCalendarEventRequest,
    FreeBusyRequest,
    FreeBusyResponse,
    RsvpRequest,
    UpdateCalendarEventRequest,
)
from app.auth.guards import load_user
from app.calendar import service
from app.calendar.freebusy import get_free_busy
from app.infrastructure.db.engine import get_db_session
from app.users.models import User


class CalendarController(Controller):
    path = "/calendar"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["calendar"]

    @get("/events")
    async def list_events(
        self,
        session: AsyncSession,
        user: User,
        start: Annotated[datetime, Parameter(query="start")],
        end: Annotated[datetime, Parameter(query="end")],
        tz: Annotated[str | None, Parameter(query="tz", max_length=64)] = None,
        employee_id: Annotated[uuid.UUID | None, Parameter(query="employee_id")] = None,
    ) -> CalendarEventListResponse:
        """The caller's events in ``[start, end)``: meetings, study slots, own Google
        cache and assignment deadlines (all-day). Reads only our database.

        ``tz`` (IANA) decides the local date of all-day deadlines. An administrator
        may pass ``employee_id`` to get that employee's study deadlines — only those.
        """
        if employee_id is not None and employee_id != user.id:
            data = await service.list_employee_deadlines(
                session, admin=user, employee_id=employee_id, start=start, end=end, timezone=tz
            )
        else:
            data = await service.list_events(
                session, user=user, start=start, end=end, timezone=tz
            )
        return CalendarEventListResponse(**data)

    @post("/events", status_code=201)
    async def create_event(
        self, session: AsyncSession, user: User, data: CreateCalendarEventRequest
    ) -> CalendarEventResponse:
        """Create an internal meeting or a study slot.

        A meeting needs ``title`` and ``end_at``; invitees come from ``attendee_ids``
        and/or ``department_id``. ``auto_create_google_meet`` and ``custom_meeting_url``
        are mutually exclusive. A study slot takes ``lesson_id`` (or ``assignment_id``)
        and, without ``end_at``, the lesson's duration. Repeating a request with the
        same ``client_request_id`` returns the event created the first time.
        """
        result = await service.create_event(
            session,
            user=user,
            type=data.type,
            title=data.title,
            description=data.description,
            start_at=data.start_at,
            end_at=data.end_at,
            timezone=data.timezone,
            attendee_ids=data.attendee_ids,
            department_id=data.department_id,
            linked_lesson_id=data.linked_lesson_id,
            lesson_id=data.lesson_id,
            assignment_id=data.assignment_id,
            auto_create_google_meet=data.auto_create_google_meet,
            custom_meeting_url=data.custom_meeting_url,
            client_request_id=data.client_request_id,
        )
        return CalendarEventResponse(**result)

    @patch("/events/{event_id:uuid}")
    async def update_event(
        self,
        session: AsyncSession,
        user: User,
        event_id: uuid.UUID,
        data: UpdateCalendarEventRequest,
    ) -> CalendarEventResponse:
        """Change time, attendees, description or link. Only the fields sent change.

        Moving a meeting resets the invitees' answers. With ``expected_version`` a
        stale client gets ``409`` instead of overwriting a newer change.
        """
        fields = {name: getattr(data, name) for name in data.model_fields_set}
        result = await service.update_event(
            session, user=user, event_id=event_id, fields=fields
        )
        return CalendarEventResponse(**result)

    @delete("/events/{event_id:uuid}", status_code=204)
    async def cancel_event(
        self, session: AsyncSession, user: User, event_id: uuid.UUID
    ) -> None:
        """Cancel an event (organizer / owner). Attendees are told; repeating is a no-op."""
        await service.cancel_event(session, user=user, event_id=event_id)

    @post("/events/{event_id:uuid}/rsvp", status_code=200)
    async def rsvp(
        self,
        session: AsyncSession,
        user: User,
        event_id: uuid.UUID,
        data: RsvpRequest,
    ) -> CalendarEventResponse:
        """Answer an invitation: ``accepted``, ``declined`` or ``tentative``."""
        result = await service.set_rsvp(
            session, user=user, event_id=event_id, status=data.status
        )
        return CalendarEventResponse(**result)

    @post("/free-busy", status_code=200)
    async def free_busy(
        self, session: AsyncSession, user: User, data: FreeBusyRequest
    ) -> FreeBusyResponse:
        """Busy intervals of colleagues in the caller's company. Never any details."""
        busy = await get_free_busy(
            session,
            caller=user,
            user_ids=data.user_ids,
            start_at=data.start_at,
            end_at=data.end_at,
        )
        return FreeBusyResponse(
            start_at=service.iso_utc(data.start_at),
            end_at=service.iso_utc(data.end_at),
            users=[
                {
                    "user_id": str(user_id),
                    "busy": [{"start_at": service.iso_utc(s), "end_at": service.iso_utc(e)} for s, e in intervals],
                }
                for user_id, intervals in busy.items()
            ],
        )

    @get("/lessons")
    async def study_lessons(
        self, session: AsyncSession, user: User
    ) -> CalendarLessonListResponse:
        """Assigned, unfinished lessons for the side panel (drag one to make a study slot)."""
        return CalendarLessonListResponse(
            items=await service.list_study_lessons(session, user=user)
        )

    @get("/people")
    async def people(
        self,
        session: AsyncSession,
        user: User,
        q: Annotated[str, Parameter(query="q", max_length=100)] = "",
        limit: Annotated[int, Parameter(ge=1, le=50)] = 20,
    ) -> CalendarPeopleResponse:
        """Find colleagues to invite by name or e-mail (own company only)."""
        return CalendarPeopleResponse(
            items=await service.search_people(session, user=user, query=q, limit=limit)
        )
