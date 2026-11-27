"""The learning side of the calendar: assignment deadlines, study slots and the lesson panel.

Deadlines. Every assignment with a due date that is not revoked has exactly one `lesson_deadline`
event - required or not, finished or overdue (its state is read from the assignment when shown).
The event is an all-day mark on the last local day the lesson can still be completed: an assignment
due at 18:00 on the 25th, or at 00:00 on the 26th, is a deadline on the 25th. The day is taken in the
platform time zone (CALENDAR_DEFAULT_TIMEZONE), so it does not depend on where a client is.
A revoked assignment has no deadline and its study slots are cancelled.

Study slots. Time an employee blocks for an assigned, unfinished lesson. A slot is only a plan:
moving or deleting it changes neither the due date nor the progress of the lesson.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Date, cast, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.errors import ValidationError
from app.core.permissions import CurrentUser
from app.db.base import AssignmentStatus, CalendarEventStatus, CalendarEventType, utcnow
from app.db.models import Assignment, CalendarEvent, Lesson, LessonVersion
from app.domains.calendar import google_export, meetings, timeutil

UNFINISHED = (AssignmentStatus.assigned, AssignmentStatus.in_progress)
ONE_MICROSECOND = timedelta(microseconds=1)
_DEADLINE = CalendarEvent.type == CalendarEventType.lesson_deadline


def player_url(lesson_id: uuid.UUID) -> str:
    """Client route of the lesson player: the one the assistant's sources and the emails link to."""
    return f"/lessons/{lesson_id}"


# --------------------------------------------------------------------------- deadlines


def deadline_date(due_at: datetime, tz: timeutil.ZoneInfo) -> date:
    """The last local day the lesson can still be completed."""
    return (due_at - ONE_MICROSECOND).astimezone(tz).date()


def _has_deadline(assignment: Assignment) -> bool:
    return assignment.due_at is not None and assignment.status != AssignmentStatus.revoked


async def sync_deadlines(session: AsyncSession, assignments: list[Assignment], settings: Settings) -> None:
    """Bring the deadline events of these assignments in line with them: create, move, rename or
    delete. Safe to repeat and to run concurrently - one assignment never gets two deadlines."""
    if not assignments:
        return
    tz = timeutil.zone(settings.calendar_default_timezone)
    gone = [a.id for a in assignments if not _has_deadline(a)]
    if gone:
        await session.execute(delete(CalendarEvent).where(_DEADLINE, CalendarEvent.assignment_id.in_(gone)))
    wanted = [a for a in assignments if _has_deadline(a)]
    if not wanted:
        return
    titles = dict(
        (
            await session.execute(
                select(LessonVersion.id, LessonVersion.title).where(
                    LessonVersion.id.in_({a.lesson_version_id for a in wanted})
                )
            )
        ).all()
    )
    rows = []
    for assignment in wanted:
        assert assignment.due_at is not None
        day = deadline_date(assignment.due_at, tz)
        start_at, end_at = timeutil.all_day_bounds(day, day + timeutil.ONE_DAY, tz)
        rows.append(
            {
                "id": uuid.uuid4(),
                "organization_id": assignment.organization_id,
                "owner_id": assignment.employee_id,
                "type": CalendarEventType.lesson_deadline,
                "status": CalendarEventStatus.confirmed,
                "title": (titles.get(assignment.lesson_version_id) or "Lesson")[:500],
                "start_at": start_at,
                "end_at": end_at,
                "timezone": tz.key,
                "all_day": True,
                "start_date": day,
                "end_date": day + timeutil.ONE_DAY,
                "is_busy": False,  # a mark on the day, not occupied time
                "lesson_id": assignment.lesson_id,
                "assignment_id": assignment.id,
                "version": 1,
            }
        )
    stmt = pg_insert(CalendarEvent).values(rows)
    new = stmt.excluded
    moved = ("title", "start_at", "end_at", "timezone", "start_date", "end_date", "lesson_id", "owner_id")
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[CalendarEvent.assignment_id],
            index_where=text("type = 'lesson_deadline'"),
            set_={
                **{name: getattr(new, name) for name in moved},
                "version": CalendarEvent.version + 1,
                "updated_at": func.now(),
            },
            # an unchanged deadline is left alone: repeating the sync changes nothing
            where=or_(*(getattr(CalendarEvent, name).is_distinct_from(getattr(new, name)) for name in moved)),
        )
    )


async def reconcile_deadlines(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, limit: int = 500
) -> int:
    """Worker: find assignments whose deadline event is missing, outdated or no longer due and fix
    them. Covers what the request path cannot: assignments made before the calendar existed, a due
    date changed in the database, a renamed lesson, a changed platform time zone."""
    tz_name = timeutil.zone(settings.calendar_default_timezone).key
    due_day = cast(func.timezone(tz_name, Assignment.due_at - text("interval '1 microsecond'")), Date)
    wanted = Assignment.due_at.is_not(None) & (Assignment.status != AssignmentStatus.revoked)
    async with sessionmaker() as session, session.begin():
        rows = list(
            await session.scalars(
                select(Assignment)
                .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
                .outerjoin(CalendarEvent, (CalendarEvent.assignment_id == Assignment.id) & _DEADLINE)
                .where(
                    or_(
                        wanted
                        & or_(
                            CalendarEvent.id.is_(None),
                            CalendarEvent.start_date != due_day,
                            CalendarEvent.title != func.left(LessonVersion.title, 500),
                            CalendarEvent.timezone != tz_name,
                        ),
                        ~wanted & CalendarEvent.id.is_not(None),
                    )
                )
                .order_by(Assignment.id)
                .limit(limit)
                .with_for_update(of=Assignment, skip_locked=True)
            )
        )
        await sync_deadlines(session, rows, settings)
    return len(rows)


async def on_assignments_created(
    session: AsyncSession, assignments: list[Assignment], settings: Settings
) -> None:
    await sync_deadlines(session, assignments, settings)


async def on_assignment_revoked(
    session: AsyncSession, user: CurrentUser | None, assignment: Assignment, settings: Settings
) -> None:
    """A revoked assignment leaves the calendar: its deadline is removed, its study slots cancelled."""
    await sync_deadlines(session, [assignment], settings)
    slots = list(
        await session.scalars(
            select(CalendarEvent)
            .where(
                CalendarEvent.assignment_id == assignment.id,
                CalendarEvent.type == CalendarEventType.study_slot,
                CalendarEvent.status == CalendarEventStatus.confirmed,
            )
            .with_for_update()
        )
    )
    for slot in slots:
        slot.status = CalendarEventStatus.cancelled
        slot.version += 1
    await session.flush()
    for slot in slots:
        meetings.emit(session, user, slot, "calendar.event_cancelled", [], reason="assignment_revoked")
        await google_export.plan(session, slot)
        meetings.audit(session, user, slot, "calendar.event_cancelled", reason="assignment_revoked")


# --------------------------------------------------------------------------- study slots


async def _plannable(
    session: AsyncSession, user: CurrentUser, assignment_id: uuid.UUID | None, lesson_id: uuid.UUID | None
) -> tuple[Assignment, LessonVersion, Lesson]:
    """The user's own unfinished assignment named by its id or by the lesson."""
    field = "assignment_id" if assignment_id is not None else "lesson_id"
    if assignment_id is None and lesson_id is None:
        raise ValidationError.single("lesson_id", "LESSON_REQUIRED", "Send lesson_id or assignment_id")
    stmt = (
        select(Assignment, LessonVersion, Lesson)
        .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
        .join(Lesson, Lesson.id == Assignment.lesson_id)
        .where(
            Assignment.employee_id == user.id,
            Assignment.organization_id == user.organization_id,
            Assignment.status != AssignmentStatus.revoked,
        )
        .order_by(Assignment.status.in_(UNFINISHED).desc(), Assignment.created_at.desc(), Assignment.id)
    )
    if assignment_id is not None:
        stmt = stmt.where(Assignment.id == assignment_id)
    if lesson_id is not None:
        stmt = stmt.where(Assignment.lesson_id == lesson_id)
    row = (await session.execute(stmt.limit(1))).first()
    if row is None:
        # somebody else's, another company's, revoked or simply not assigned: one answer
        raise ValidationError.single(field, "LESSON_NOT_ASSIGNED", "This lesson is not assigned to you")
    assignment, version, lesson = row
    if assignment.status not in UNFINISHED:
        raise ValidationError.single(
            field, "ASSIGNMENT_NOT_ACTIVE", "The lesson is already completed or its deadline has passed"
        )
    return assignment, version, lesson


def default_duration(version: LessonVersion, lesson: Lesson, settings: Settings) -> int:
    """Seconds a slot lasts unless the employee chooses otherwise: the "duration" of the lesson, or
    the platform default when the lesson has none."""
    return version.duration_seconds or lesson.duration_seconds or settings.calendar_default_slot_minutes * 60


async def create_slot(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    *,
    assignment_id: uuid.UUID | None,
    lesson_id: uuid.UUID | None,
    start_at: datetime,
    end_at: datetime | None,
    timezone: str | None,
    idempotency_key: str | None,
) -> tuple[CalendarEvent, bool]:
    """Block time for an assigned lesson. Without end_at the slot lasts as long as the lesson."""
    if idempotency_key and (existing := await meetings.by_key(session, user, idempotency_key)):
        return existing, False
    assignment, version, lesson = await _plannable(session, user, assignment_id, lesson_id)
    start = timeutil.require_aware(start_at, "start_at").astimezone(UTC)
    if end_at is None:
        end_at = start + timedelta(seconds=default_duration(version, lesson, settings))
    start, end = meetings.interval(start, end_at, settings)
    event = CalendarEvent(
        id=uuid.uuid4(),
        organization_id=user.organization_id,
        owner_id=user.id,
        type=CalendarEventType.study_slot,
        status=CalendarEventStatus.confirmed,
        title=version.title[:500],
        start_at=start,
        end_at=end,
        timezone=timeutil.zone(timezone or settings.calendar_default_timezone).key,
        all_day=False,
        is_busy=True,
        lesson_id=lesson.id,
        assignment_id=assignment.id,
        version=1,
        idempotency_key=idempotency_key or None,
    )
    if existing := await meetings.store_new(session, user, event):
        return existing, False
    meetings.emit(session, user, event, "calendar.event_created", [])
    meetings.audit(session, user, event, "calendar.event_created", start_at=start, end_at=end)
    await google_export.plan(session, event)
    return event, True


# --------------------------------------------------------------------------- lesson panel


@dataclass(frozen=True, slots=True)
class PanelLesson:
    assignment: Assignment
    title: str
    duration_seconds: int
    deadline_date: date | None
    planned_slots: int
    next_slot_at: datetime | None


async def panel(
    session: AsyncSession, user: CurrentUser, settings: Settings, limit: int = 200
) -> list[PanelLesson]:
    """Assigned lessons the user has not finished: nearest deadline first, then required ones."""
    rows = (
        await session.execute(
            select(Assignment, LessonVersion, Lesson)
            .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
            .join(Lesson, Lesson.id == Assignment.lesson_id)
            .where(
                Assignment.employee_id == user.id,
                Assignment.organization_id == user.organization_id,
                Assignment.status.in_(UNFINISHED),
            )
            .order_by(
                Assignment.due_at.asc().nulls_last(),
                Assignment.is_required.desc(),
                LessonVersion.title,
                Assignment.id,
            )
            .limit(limit)
        )
    ).all()
    if not rows:
        return []
    slots = {
        assignment_id: (count, first)
        for assignment_id, count, first in await session.execute(
            select(CalendarEvent.assignment_id, func.count(), func.min(CalendarEvent.start_at))
            .where(
                CalendarEvent.owner_id == user.id,
                CalendarEvent.type == CalendarEventType.study_slot,
                CalendarEvent.status == CalendarEventStatus.confirmed,
                CalendarEvent.end_at > utcnow(),
                CalendarEvent.assignment_id.in_([assignment.id for assignment, _, _ in rows]),
            )
            .group_by(CalendarEvent.assignment_id)
        )
    }
    tz = timeutil.zone(settings.calendar_default_timezone)
    return [
        PanelLesson(
            assignment=assignment,
            title=version.title,
            duration_seconds=default_duration(version, lesson, settings),
            deadline_date=deadline_date(assignment.due_at, tz) if assignment.due_at else None,
            planned_slots=slots.get(assignment.id, (0, None))[0],
            next_slot_at=slots.get(assignment.id, (0, None))[1],
        )
        for assignment, version, lesson in rows
    ]
