import uuid
from datetime import date, datetime
from typing import Annotated, Literal

import msgspec
from litestar import Controller, Response, delete, get, patch, post
from litestar.params import Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.errors import ValidationError
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.base import AssignmentStatus, CalendarEventStatus, CalendarEventType, RsvpStatus
from app.domains.calendar import freebusy, google_accounts, learning, meetings, people, service
from app.domains.calendar.access import Visibility
from app.domains.calendar.service import EventView


class PersonOut(Schema):
    user_id: uuid.UUID
    full_name: str


class AttendeeOut(Schema):
    user_id: uuid.UUID
    full_name: str
    rsvp_status: RsvpStatus
    responded_at: datetime | None


class LessonOut(Schema):
    lesson_id: uuid.UUID
    title: str
    duration_seconds: int | None
    # set for the owner's study slots and deadlines: the assignment to open in the player
    assignment_id: uuid.UUID | None
    # study slots and deadlines only; null for a lesson linked to a meeting
    assignment_status: AssignmentStatus | None
    is_required: bool | None
    due_at: datetime | None
    # where "Start the lesson" leads: the same client route the assistant and the emails link to
    player_url: str | None


class ConferenceOut(Schema):
    provider: Literal["google_meet"]
    status: Literal["pending", "ready", "failed"]


class EventPermissions(Schema):
    can_edit: bool
    can_cancel: bool
    can_rsvp: bool


class CalendarEventOut(Schema):
    """An event of the calendar grid.

    `visibility: "full"` - every field is filled. `visibility: "busy"` - somebody else's event the
    viewer may only know the time of: `type` is "busy", and id, title, description, link, organizer,
    attendees, lesson, source and version are null.
    """

    id: uuid.UUID | None
    type: Literal["internal_meeting", "study_slot", "lesson_deadline", "external_google", "busy"]
    visibility: Literal["full", "busy"]
    owner_id: uuid.UUID
    status: CalendarEventStatus
    start_at: datetime
    end_at: datetime
    timezone: str | None
    all_day: bool
    # all-day events: local dates to draw, end exclusive; null for timed events
    start_date: date | None
    end_date: date | None
    title: str | None
    description: str | None
    meeting_url: str | None
    organizer: PersonOut | None
    attendees: list[AttendeeOut] | None
    my_rsvp: RsvpStatus | None
    lesson: LessonOut | None
    source: Literal["platform", "google"] | None
    # Google Meet of an internal meeting: pending (the link is being made), ready (it is meeting_url),
    # failed (Google did not make one: send your own link or ask again); null when there is none
    conference: ConferenceOut | None
    permissions: EventPermissions
    version: int | None
    updated_at: datetime | None


class GoogleSyncOut(Schema):
    """Google connection of the calendar owner. "connected": linked, events not imported yet;
    "reconnect_required": Google no longer accepts the connection, the owner has to connect again."""

    connected: bool
    status: Literal["not_connected", "connected", "syncing", "synced", "error", "reconnect_required"]
    last_synced_at: datetime | None
    # the period Google events were imported for; outside it the owner's Google calendar is unknown
    window_start: datetime | None
    window_end: datetime | None


class SyncOut(Schema):
    google: GoogleSyncOut


class CalendarEventsOut(Schema):
    owner_id: uuid.UUID
    start: datetime
    end: datetime
    items: list[CalendarEventOut]
    # true when the range holds more events than one response may carry; narrow the range
    truncated: bool
    sync: SyncOut


class EventCreate(Schema):
    """A meeting (`internal_meeting`) or time blocked for an assigned lesson (`study_slot`).

    A meeting needs `title` and `end_at`. A study slot needs `lesson_id` or `assignment_id`; its
    title is the lesson's, and without `end_at` it lasts as long as the lesson. Fields of the other
    type are rejected.
    """

    start_at: datetime
    type: Literal["internal_meeting", "study_slot"] = "internal_meeting"
    title: Annotated[str, msgspec.Meta(min_length=1, max_length=500)] | None = None
    end_at: datetime | None = None
    # study slot: the assigned lesson to plan, by lesson or by assignment
    lesson_id: uuid.UUID | None = None
    assignment_id: uuid.UUID | None = None
    # IANA zone the meeting is planned in; the server default is used when it is not sent
    timezone: Annotated[str, msgspec.Meta(max_length=64)] | None = None
    description: Annotated[str, msgspec.Meta(max_length=5000)] | None = None
    attendee_ids: Annotated[list[uuid.UUID], msgspec.Meta(max_length=500)] = []
    # invite everybody who is in the department (sub-departments included) right now
    department_id: uuid.UUID | None = None
    linked_lesson_id: uuid.UUID | None = None
    auto_create_google_meet: bool = False
    custom_meeting_url: Annotated[str, msgspec.Meta(max_length=2000)] | None = None
    # generated by the client once per form: a repeated request with the same value creates nothing
    idempotency_key: Annotated[str, msgspec.Meta(min_length=1, max_length=128)] | None = None


class EventUpdate(Schema):
    """Only the fields that are sent are changed. `version` is the version the client has loaded."""

    version: int
    title: Annotated[str, msgspec.Meta(min_length=1, max_length=500)] | msgspec.UnsetType = msgspec.UNSET
    description: Annotated[str, msgspec.Meta(max_length=5000)] | None | msgspec.UnsetType = msgspec.UNSET
    start_at: datetime | msgspec.UnsetType = msgspec.UNSET
    end_at: datetime | msgspec.UnsetType = msgspec.UNSET
    timezone: Annotated[str, msgspec.Meta(max_length=64)] | msgspec.UnsetType = msgspec.UNSET
    # the new full list of invited colleagues
    attendee_ids: Annotated[list[uuid.UUID], msgspec.Meta(max_length=500)] | msgspec.UnsetType = msgspec.UNSET
    # add the people of a department to the list
    department_id: uuid.UUID | msgspec.UnsetType = msgspec.UNSET
    linked_lesson_id: uuid.UUID | None | msgspec.UnsetType = msgspec.UNSET
    # ask Google for a Meet link (instead of the current link); the organizer's Google must be connected
    auto_create_google_meet: bool | msgspec.UnsetType = msgspec.UNSET
    custom_meeting_url: Annotated[str, msgspec.Meta(max_length=2000)] | None | msgspec.UnsetType = (
        msgspec.UNSET
    )


class ColleagueOut(Schema):
    user_id: uuid.UUID
    first_name: str
    last_name: str
    email: str
    department_id: uuid.UUID | None
    department_name: str | None


class DepartmentChoiceOut(Schema):
    department_id: uuid.UUID
    name: str
    path: str
    # active people an invitation of this department reaches now, sub-departments included
    members: int


class RsvpIn(Schema):
    status: Literal["accepted", "declined", "tentative"]


class FreeBusyRequest(Schema):
    user_ids: Annotated[list[uuid.UUID], msgspec.Meta(min_length=1, max_length=200)]
    start_at: datetime
    end_at: datetime


class BusyInterval(Schema):
    start_at: datetime
    end_at: datetime


class PersonBusyOut(Schema):
    user_id: uuid.UUID
    busy: list[BusyInterval]
    # "not_connected": the Google calendar of the person is unknown to us, so time outside `busy`
    # is free only as far as the platform knows - not a guarantee
    external_calendar: Literal["not_connected", "synced", "stale"]
    external_synced_at: datetime | None


class FreeBusyOut(Schema):
    start_at: datetime
    end_at: datetime
    calendars: list[PersonBusyOut]


class PanelLessonOut(Schema):
    """An assigned unfinished lesson for the planning panel."""

    assignment_id: uuid.UUID
    lesson_id: uuid.UUID
    title: str
    # how long a slot for this lesson lasts by default
    duration_seconds: int
    due_at: datetime | None
    # the day the deadline is shown on in the calendar
    deadline_date: date | None
    is_required: bool
    status: AssignmentStatus
    player_url: str
    # study slots that have not ended yet
    planned_slots: int
    next_slot_at: datetime | None


SLOT_ONLY_MEETING_FIELDS = (
    "title",
    "description",
    "attendee_ids",
    "department_id",
    "linked_lesson_id",
    "auto_create_google_meet",
    "custom_meeting_url",
)


def _only(data: Schema, foreign: tuple[str, ...], reason: str) -> None:
    """Reject fields that belong to the other event type instead of silently ignoring them."""
    sent = [name for name in foreign if getattr(data, name) not in (None, False, [])]
    if sent:
        raise ValidationError(
            f"{reason} {', '.join(sent)}",
            errors=[{"field": name, "code": "FIELD_NOT_ALLOWED"} for name in sent],
        )


async def _google_sync(session: AsyncSession, user: CurrentUser, owner_id: uuid.UUID) -> GoogleSyncOut:
    account = (await google_accounts.accounts_of(session, user.organization_id, [owner_id])).get(owner_id)
    if account is not None and owner_id == user.id:
        # opening one's own calendar refreshes it in the background; this request does not wait
        await google_accounts.request_sync_if_stale(session, account, get_settings())
    status = google_accounts.sync_status(account)
    return GoogleSyncOut(
        connected=account is not None,
        status=status,  # type: ignore[arg-type]
        last_synced_at=account.last_synced_at if account else None,
        window_start=account.sync_window_start if account else None,
        window_end=account.sync_window_end if account else None,
    )


NO_PERMISSIONS = EventPermissions(can_edit=False, can_cancel=False, can_rsvp=False)


def to_event(view: EventView, viewer_id: uuid.UUID) -> CalendarEventOut:
    event = view.event
    if view.visibility != Visibility.full:
        return CalendarEventOut(
            id=None,
            type="busy",
            visibility="busy",
            owner_id=event.owner_id,
            status=event.status,
            start_at=event.start_at,
            end_at=event.end_at,
            timezone=None,
            all_day=event.all_day,
            start_date=event.start_date,
            end_date=event.end_date,
            title=None,
            description=None,
            meeting_url=None,
            organizer=None,
            attendees=None,
            my_rsvp=None,
            lesson=None,
            source=None,
            conference=None,
            permissions=NO_PERMISSIONS,
            version=None,
            updated_at=None,
        )
    is_meeting = event.type == CalendarEventType.internal_meeting
    lesson = None
    if view.lesson is not None:
        mine = event.owner_id == viewer_id
        assignment, version = view.assignment, view.lesson_version
        lesson = LessonOut(
            lesson_id=view.lesson.id,
            # an employee studies the version that was assigned, so its title and length are shown
            title=version.title if version else view.lesson.title,
            duration_seconds=(version.duration_seconds if version else None) or view.lesson.duration_seconds,
            assignment_id=event.assignment_id if mine else None,
            assignment_status=assignment.status if assignment else None,
            is_required=assignment.is_required if assignment else None,
            due_at=assignment.due_at if assignment else None,
            player_url=learning.player_url(view.lesson.id) if assignment and mine else None,
        )
    return CalendarEventOut(
        id=event.id,
        type=event.type.value,
        visibility="full",
        owner_id=event.owner_id,
        status=event.status,
        start_at=event.start_at,
        end_at=event.end_at,
        timezone=event.timezone,
        all_day=event.all_day,
        start_date=event.start_date,
        end_date=event.end_date,
        title=event.title,
        description=event.description,
        meeting_url=event.meeting_url,
        organizer=(
            PersonOut(user_id=view.organizer.id, full_name=view.organizer.full_name)
            if view.organizer is not None
            else None
        ),
        attendees=(
            [
                AttendeeOut(
                    user_id=person.id,
                    full_name=person.full_name,
                    rsvp_status=attendee.rsvp_status,
                    responded_at=attendee.responded_at,
                )
                for attendee, person in view.attendees
            ]
            if is_meeting
            else None
        ),
        my_rsvp=view.my_rsvp,
        lesson=lesson,
        source="google" if event.type == CalendarEventType.external_google else "platform",
        conference=(
            ConferenceOut(provider="google_meet", status=event.conference_state)  # type: ignore[arg-type]
            if event.conference_state in ("pending", "ready", "failed")
            else None
        ),
        permissions=EventPermissions(
            can_edit=view.can_edit, can_cancel=view.can_cancel, can_rsvp=view.can_rsvp
        ),
        version=event.version,
        updated_at=event.updated_at,
    )


class CalendarController(Controller):
    path = "/calendar"
    tags = ["Calendar"]

    @get("/events")
    async def list_events(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        start: Annotated[
            datetime,
            Parameter(description="Start of the range, ISO 8601 with a UTC offset (inclusive)"),
        ],
        end: Annotated[
            datetime,
            Parameter(description="End of the range, ISO 8601 with a UTC offset (exclusive)"),
        ],
        timezone: Annotated[
            str | None,
            Parameter(
                max_length=64,
                description="IANA zone of the grid, e.g. Europe/Moscow. Decides which all-day events "
                "fall into the range; without it the offsets of start and end are used",
            ),
        ] = None,
        user_id: Annotated[
            uuid.UUID | None,
            Parameter(description="A colleague's calendar instead of your own; private events come as busy"),
        ] = None,
    ) -> CalendarEventsOut:
        """Events that intersect [start, end): own events of all four types and meetings the user is
        invited to. Served from the local database; Google is never called from this request."""
        result = await service.list_events(
            db_session,
            current_user,
            get_settings(),
            start=start,
            end=end,
            tz_name=timezone,
            user_id=user_id,
        )
        return CalendarEventsOut(
            owner_id=result.owner_id,
            start=result.start,
            end=result.end,
            items=[to_event(view, current_user.id) for view in result.items],
            truncated=result.truncated,
            sync=SyncOut(google=await _google_sync(db_session, current_user, result.owner_id)),
        )

    @get("/events/{event_id:uuid}")
    async def get_event(
        self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID
    ) -> CalendarEventOut:
        """One event with all details: for its owner, the organizer and the invited colleagues.
        Everybody else, another company included, gets 404."""
        view = await service.get_event(db_session, current_user, get_settings(), event_id)
        return to_event(view, current_user.id)

    @post("/events")
    async def create_event(
        self, db_session: AsyncSession, current_user: CurrentUser, data: EventCreate
    ) -> Response[CalendarEventOut]:
        """Create an internal meeting (any employee, colleagues of the same company only) or a
        study slot for a lesson assigned to the caller.
        201 for a new event, 200 when the same idempotency_key was already used (same event)."""
        settings = get_settings()
        if data.type == "study_slot":
            _only(data, SLOT_ONLY_MEETING_FIELDS, "A study slot has no")
            event, created = await learning.create_slot(
                db_session,
                current_user,
                settings,
                assignment_id=data.assignment_id,
                lesson_id=data.lesson_id,
                start_at=data.start_at,
                end_at=data.end_at,
                timezone=data.timezone,
                idempotency_key=data.idempotency_key,
            )
            view = await service.get_event(db_session, current_user, settings, event.id)
            return Response(to_event(view, current_user.id), status_code=201 if created else 200)
        _only(data, ("lesson_id", "assignment_id"), "Link a lesson to a meeting with linked_lesson_id, not")
        if data.title is None:
            raise ValidationError.single("title", "TITLE_REQUIRED", "title is required for a meeting")
        if data.end_at is None:
            raise ValidationError.single("end_at", "END_REQUIRED", "end_at is required for a meeting")
        event, created = await meetings.create_meeting(
            db_session,
            current_user,
            settings,
            title=data.title,
            start_at=data.start_at,
            end_at=data.end_at,
            timezone=data.timezone,
            description=data.description,
            attendee_ids=data.attendee_ids,
            department_id=data.department_id,
            linked_lesson_id=data.linked_lesson_id,
            auto_create_google_meet=data.auto_create_google_meet,
            custom_meeting_url=data.custom_meeting_url,
            idempotency_key=data.idempotency_key,
        )
        view = await service.get_event(db_session, current_user, settings, event.id)
        return Response(to_event(view, current_user.id), status_code=201 if created else 200)

    @patch("/events/{event_id:uuid}")
    async def update_event(
        self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID, data: EventUpdate
    ) -> CalendarEventOut:
        """Change a meeting: the organizer only. 409 VERSION_CONFLICT if it changed since `version`."""
        settings = get_settings()
        changes = {
            name: getattr(data, name)
            for name in data.__struct_fields__
            if name != "version" and getattr(data, name) is not msgspec.UNSET
        }
        await meetings.update_event(
            db_session, current_user, settings, event_id, expected_version=data.version, changes=changes
        )
        view = await service.get_event(db_session, current_user, settings, event_id)
        return to_event(view, current_user.id)

    @delete("/events/{event_id:uuid}")
    async def cancel_event(
        self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID
    ) -> None:
        """Cancel a meeting: the organizer only. Repeating the request is safe."""
        await meetings.cancel_event(db_session, current_user, get_settings(), event_id)

    @post("/events/{event_id:uuid}/rsvp", status_code=200)
    async def rsvp(
        self, db_session: AsyncSession, current_user: CurrentUser, event_id: uuid.UUID, data: RsvpIn
    ) -> CalendarEventOut:
        """Answer an invitation: accepted, declined or tentative. Only the invited colleague, only
        their own answer; repeating the same answer is harmless."""
        settings = get_settings()
        await meetings.respond(db_session, current_user, settings, event_id, RsvpStatus(data.status))
        view = await service.get_event(db_session, current_user, settings, event_id)
        return to_event(view, current_user.id)

    @get("/colleagues")
    async def colleagues(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        q: Annotated[str | None, Parameter(max_length=100, description="Name, surname or email")] = None,
        department_id: uuid.UUID | None = None,
        limit: Annotated[int, Parameter(ge=1, le=50)] = 20,
    ) -> list[ColleagueOut]:
        """People who can be invited: active users of the caller's company, without the caller."""
        found = await people.search(
            db_session, current_user, query=q, department_id=department_id, limit=limit
        )
        return [
            ColleagueOut(
                user_id=c.user.id,
                first_name=c.user.first_name,
                last_name=c.user.last_name,
                email=c.user.email,
                department_id=c.user.department_id,
                department_name=c.department_name,
            )
            for c in found
        ]

    @get("/departments")
    async def departments(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        q: Annotated[str | None, Parameter(max_length=100)] = None,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 50,
    ) -> list[DepartmentChoiceOut]:
        """Departments that can be invited as a whole."""
        found = await people.departments(db_session, current_user, query=q, limit=limit)
        return [
            DepartmentChoiceOut(
                department_id=d.department.id, name=d.department.name, path=d.path, members=d.members
            )
            for d in found
        ]

    @post("/free-busy", status_code=200)
    async def free_busy(
        self, db_session: AsyncSession, current_user: CurrentUser, data: FreeBusyRequest
    ) -> FreeBusyOut:
        """Occupied intervals of colleagues: time only, merged, no titles, links or event ids."""
        result = await freebusy.free_busy(
            db_session,
            current_user,
            get_settings(),
            user_ids=data.user_ids,
            start_at=data.start_at,
            end_at=data.end_at,
        )
        accounts = await google_accounts.accounts_of(
            db_session, current_user.organization_id, [person.user_id for person in result]
        )

        def external(
            user_id: uuid.UUID,
        ) -> tuple[Literal["not_connected", "synced", "stale"], datetime | None]:
            account = accounts.get(user_id)
            if account is None:
                return "not_connected", None
            # connected but not imported yet, or the connection is lost: what Google holds is unknown
            fresh = google_accounts.is_fresh(account)
            return ("synced" if fresh else "stale"), account.last_synced_at

        calendars = []
        for person in result:
            state, synced_at = external(person.user_id)
            calendars.append(
                PersonBusyOut(
                    user_id=person.user_id,
                    busy=[BusyInterval(start_at=begin, end_at=finish) for begin, finish in person.busy],
                    external_calendar=state,
                    external_synced_at=synced_at,
                )
            )
        return FreeBusyOut(start_at=data.start_at, end_at=data.end_at, calendars=calendars)

    @get("/lessons")
    async def lessons(self, db_session: AsyncSession, current_user: CurrentUser) -> list[PanelLessonOut]:
        """Lessons assigned to the caller and not finished yet, for dragging onto the grid:
        nearest deadline first, then required ones."""
        found = await learning.panel(db_session, current_user, get_settings())
        return [
            PanelLessonOut(
                assignment_id=item.assignment.id,
                lesson_id=item.assignment.lesson_id,
                title=item.title,
                duration_seconds=item.duration_seconds,
                due_at=item.assignment.due_at,
                deadline_date=item.deadline_date,
                is_required=item.assignment.is_required,
                status=item.assignment.status,
                player_url=learning.player_url(item.assignment.lesson_id),
                planned_slots=item.planned_slots,
                next_slot_at=item.next_slot_at,
            )
            for item in found
        ]
