"""Who may see and change what in the calendar. Every calendar endpoint decides through this module.

Visibility of an event for a viewer:

- full   - every field;
- busy   - only the occupied interval: no id, title, description, link, lesson or attendees;
- hidden - the event does not exist for the viewer.

Rules (the company is always the one of the session, another company is `hidden`):

| event            | owner | attendee | other colleague / admin                         |
|------------------|-------|----------|--------------------------------------------------|
| internal_meeting | full  | full     | busy (admin: full if CALENDAR_ADMIN_MANAGES_MEETINGS) |
| study_slot       | full  | -        | busy                                             |
| external_google  | full  | -        | busy, for the admin too                          |
| lesson_deadline  | full  | -        | full for those who may read the owner's assignments (admin, manager of the department), otherwise hidden |

Cancelled events and events that do not occupy time are never shown as "busy".
"""

import enum
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.errors import NotFoundError
from app.core.permissions import CurrentUser, check_permission
from app.db.base import CalendarEventStatus, CalendarEventType, UserStatus
from app.db.models import CalendarEvent, Department, DepartmentMembership, User


class Visibility(enum.StrEnum):
    full = "full"
    busy = "busy"
    hidden = "hidden"


@dataclass(frozen=True, slots=True)
class Viewer:
    """The current user together with what they may know about the calendar owner."""

    user: CurrentUser
    # may the viewer read the assignments (and therefore the lesson deadlines) of the calendar owner
    reads_owner_assignments: bool = False


def _admin_manages(viewer: CurrentUser, event: CalendarEvent, settings: Settings) -> bool:
    return (
        settings.calendar_admin_manages_meetings
        and viewer.is_admin
        and event.type == CalendarEventType.internal_meeting
    )


def visibility(viewer: Viewer, event: CalendarEvent, *, is_attendee: bool, settings: Settings) -> Visibility:
    user = viewer.user
    if event.organization_id != user.organization_id:
        return Visibility.hidden
    if event.owner_id == user.id:
        return Visibility.full
    if event.type == CalendarEventType.internal_meeting and (
        is_attendee or _admin_manages(user, event, settings)
    ):
        return Visibility.full
    if event.type == CalendarEventType.lesson_deadline:
        return Visibility.full if viewer.reads_owner_assignments else Visibility.hidden
    # somebody else's meeting, study slot or Google event: the interval at most
    if event.status == CalendarEventStatus.cancelled or not event.is_busy:
        return Visibility.hidden
    return Visibility.busy


def manages(user: CurrentUser, event: CalendarEvent, settings: Settings) -> bool:
    """Is the event the user's to change: the organizer's meeting, the owner's study slot.
    Deadlines belong to the system, Google events to Google."""
    if event.organization_id != user.organization_id:
        return False
    if event.type == CalendarEventType.internal_meeting:
        return event.owner_id == user.id or _admin_manages(user, event, settings)
    if event.type == CalendarEventType.study_slot:
        return event.owner_id == user.id
    return False


def can_edit(user: CurrentUser, event: CalendarEvent, settings: Settings) -> bool:
    """Change time, text, link or attendees of an event that is still on."""
    return event.status != CalendarEventStatus.cancelled and manages(user, event, settings)


def can_cancel(user: CurrentUser, event: CalendarEvent, settings: Settings) -> bool:
    return can_edit(user, event, settings)


def can_rsvp(user: CurrentUser, event: CalendarEvent, *, is_attendee: bool) -> bool:
    """An invited colleague answers for themselves only; the organizer has nothing to answer."""
    return (
        event.organization_id == user.organization_id
        and event.type == CalendarEventType.internal_meeting
        and event.status == CalendarEventStatus.confirmed
        and is_attendee
        and event.owner_id != user.id
    )


async def colleague(session: AsyncSession, user: CurrentUser, user_id: uuid.UUID) -> User:
    """An active user of the viewer's own company, or the same 404 as for an unknown id."""
    target = await session.scalar(
        select(User).where(
            User.id == user_id,
            User.organization_id == user.organization_id,
            User.status == UserStatus.active,
        )
    )
    if target is None:
        raise NotFoundError("User not found")
    return target


async def viewer_of(session: AsyncSession, user: CurrentUser, owner: User | None) -> Viewer:
    """Viewer of `owner`'s calendar (None or the user themself = their own calendar)."""
    if owner is None or owner.id == user.id or user.is_admin:
        return Viewer(user=user, reads_owner_assignments=True)
    department_ids = await session.scalars(
        select(Department.id)
        .outerjoin(
            DepartmentMembership,
            (DepartmentMembership.department_id == Department.id)
            & (DepartmentMembership.user_id == owner.id)
            & (DepartmentMembership.organization_id == owner.organization_id),
        )
        .where(
            Department.organization_id == owner.organization_id,
            (Department.id == owner.department_id) | DepartmentMembership.id.is_not(None),
        )
    )
    paths = await session.scalars(select(Department.path).where(Department.id.in_(department_ids)))
    reads = any(check_permission(user, "assignments:read:department", department_path=path) for path in paths)
    return Viewer(user=user, reads_owner_assignments=reads)
