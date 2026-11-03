"""Request/response contracts of the corporate calendar (docs/AGENTS.md §24)."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

CreatableEventType = Literal["internal_meeting", "study_slot"]
RsvpValue = Literal["accepted", "declined", "tentative"]


class CreateCalendarEventRequest(BaseModel):
    type: CreatableEventType
    # Required for meetings; a study slot defaults to the lesson title.
    title: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=10_000)
    start_at: AwareDatetime
    # Optional only for a study slot: defaults to the lesson duration.
    end_at: AwareDatetime | None = None
    # IANA zone the author plans in; display and all-day dates only.
    timezone: str = Field(default="UTC", max_length=64)
    attendee_ids: list[uuid.UUID] = Field(default_factory=list)
    department_id: uuid.UUID | None = None
    linked_lesson_id: uuid.UUID | None = None
    # study_slot: the lesson (or, precisely, the assignment) being scheduled.
    lesson_id: uuid.UUID | None = None
    assignment_id: uuid.UUID | None = None
    auto_create_google_meet: bool = False
    custom_meeting_url: str | None = Field(default=None, max_length=2048)
    # Makes the POST idempotent for this author.
    client_request_id: str | None = Field(default=None, min_length=1, max_length=64)


class UpdateCalendarEventRequest(BaseModel):
    """Partial update: only the fields present in the body are changed."""

    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=10_000)
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    timezone: str | None = Field(default=None, max_length=64)
    # Full replacement of the invited set (plus the department expansion, if any).
    attendee_ids: list[uuid.UUID] | None = None
    department_id: uuid.UUID | None = None
    linked_lesson_id: uuid.UUID | None = None
    auto_create_google_meet: bool | None = None
    custom_meeting_url: str | None = Field(default=None, max_length=2048)
    # Reject the change (409) when the event moved on since the client read it.
    expected_version: int | None = Field(default=None, ge=1)


class RsvpRequest(BaseModel):
    status: RsvpValue


class FreeBusyRequest(BaseModel):
    user_ids: list[uuid.UUID] = Field(min_length=1)
    start_at: AwareDatetime
    end_at: AwareDatetime


class CalendarAttendeeResponse(BaseModel):
    user_id: str
    name: str
    email: str
    rsvp_status: str
    is_organizer: bool


class CalendarEventResponse(BaseModel):
    id: str
    type: str
    status: str
    title: str
    description: str | None = None
    start_at: str
    end_at: str
    timezone: str
    all_day: bool = False
    # All-day items: the calendar date in ``timezone`` the item belongs to.
    local_date: str | None = None
    # Exclusive: the day after the last day covered.
    end_local_date: str | None = None
    version: int = 1
    owner_id: str | None = None
    organizer_id: str | None = None
    lesson_id: str | None = None
    assignment_id: str | None = None
    department_id: str | None = None
    meeting_url: str | None = None
    meeting_url_source: str | None = None
    conference_status: str | None = None
    my_rsvp: str | None = None
    attendees: list[CalendarAttendeeResponse] = Field(default_factory=list)
    # lesson_deadline extras
    due_at: str | None = None
    is_required: bool | None = None
    assignment_status: str | None = None
    readonly: bool = False


class CalendarEventListResponse(BaseModel):
    start_at: str
    end_at: str
    timezone: str
    items: list[CalendarEventResponse]


class BusyInterval(BaseModel):
    start_at: str
    end_at: str


class UserBusyResponse(BaseModel):
    user_id: str
    busy: list[BusyInterval]


class FreeBusyResponse(BaseModel):
    start_at: str
    end_at: str
    users: list[UserBusyResponse]


class CalendarLessonResponse(BaseModel):
    assignment_id: str
    lesson_id: str
    title: str
    status: str
    is_required: bool
    due_at: str | None = None
    overdue: bool = False
    duration_seconds: int | None = None
    # Length of a study slot created from this lesson.
    default_slot_minutes: int
    next_slot_start_at: str | None = None


class CalendarLessonListResponse(BaseModel):
    items: list[CalendarLessonResponse]


class CalendarPersonResponse(BaseModel):
    user_id: str
    name: str
    email: str
    position: str | None = None
    department_id: str | None = None


class CalendarPeopleResponse(BaseModel):
    items: list[CalendarPersonResponse]
