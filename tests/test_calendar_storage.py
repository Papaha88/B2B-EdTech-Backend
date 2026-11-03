"""Calendar storage: four event types, constraints, UTC / IANA / all-day, ranges,
and the migrations (docs/AGENTS.md §24.2)."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from app.api.errors import AuthorizationError, NotFoundError, ValidationError
from app.assignments.models import Assignment
from app.calendar import service
from app.calendar.models import CalendarEvent, CalendarEventAttendee
from app.lessons.service import add_block, create_lesson, publish_lesson
from app.users.models import User

T0 = datetime(2026, 10, 25, 10, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parent.parent


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


# ------------------------------------------------------------------- helpers


async def _user(session, organization, name="Emp", role="employee"):
    user = User(
        organization_id=organization.id,
        email=f"{name.lower()}-{uuid.uuid4().hex[:8]}@test.local",
        first_name=name,
        last_name="Worker",
        status="active",
        role_code=role,
    )
    session.add(user)
    await session.flush()
    return user


async def _assignment(session, organization, admin, employee, *, title="Cloud", **kw):
    lesson = await create_lesson(
        session, organization_id=organization.id, actor_id=admin.id, title=title
    )
    await session.flush()
    await add_block(
        session, organization_id=organization.id, actor_id=admin.id,
        lesson_id=lesson.id, block_type="text", payload={"content": "<p>Read</p>"},
    )
    version = await publish_lesson(
        session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id
    )
    assignment = Assignment(
        organization_id=organization.id, employee_id=employee.id, lesson_id=lesson.id,
        lesson_version_id=version.id, assigned_by=admin.id, is_required=True,
        status=kw.pop("status", "assigned"), **kw,
    )
    session.add(assignment)
    await session.flush()
    return lesson, assignment


def _event(org, owner, type_="internal_meeting", **kw) -> CalendarEvent:
    kw.setdefault("title", "Event")
    kw.setdefault("start_at", at(0))
    kw.setdefault("end_at", at(1))
    kw.setdefault("timezone", "UTC")
    if type_ == "internal_meeting":
        kw.setdefault("organizer_id", owner.id)
    return CalendarEvent(organization_id=org.id, owner_id=owner.id, type=type_, **kw)


def _deadline(org, owner, lesson, assignment, local_date, zone="Europe/Moscow") -> CalendarEvent:
    event = CalendarEvent(
        organization_id=org.id, owner_id=owner.id, type="lesson_deadline", title=lesson.title,
        lesson_id=lesson.id, assignment_id=assignment.id, timezone=zone,
    )
    service.set_all_day(event, local_date)
    return event


async def _rejected(session, event, constraint: str) -> None:
    """The database refuses ``event``, naming ``constraint``; the session stays usable."""
    with pytest.raises(IntegrityError) as exc:
        async with session.begin_nested():
            session.add(event)
            await session.flush()
    assert constraint in str(exc.value), str(exc.value)


@pytest.fixture
async def ctx(session, organization, admin):
    emp = await _user(session, organization, "Ann")
    lesson, assignment = await _assignment(session, organization, admin, emp)
    return {"org": organization, "admin": admin, "emp": emp, "lesson": lesson, "a": assignment}


# --------------------------------------------------------------- four types


class TestFourTypes:
    async def test_each_type_is_stored_and_read_back(self, session, ctx):
        org, emp, lesson, a = ctx["org"], ctx["emp"], ctx["lesson"], ctx["a"]
        guest = await _user(session, org, "Bob")

        meeting = _event(org, emp, title="Sync", meeting_url="https://zoom.us/j/1",
                         meeting_url_source="custom", lesson_id=lesson.id)
        slot = _event(org, emp, "study_slot", lesson_id=lesson.id, assignment_id=a.id)
        deadline = _deadline(org, emp, lesson, a, date(2026, 10, 26))
        google = _event(
            org, emp, "external_google", title="Doctor", external_id="g1",
            external_calendar_id="primary", external_etag='"123"',
            external_ical_uid="g1@google.com", external_updated_at=at(-5),
        )
        session.add_all([meeting, slot, deadline, google])
        await session.flush()
        # participants and RSVP live in their own table
        session.add(CalendarEventAttendee(
            organization_id=org.id, event_id=meeting.id, user_id=guest.id, rsvp_status="tentative"
        ))
        await session.flush()

        rows = {
            e.type: e for e in (await session.execute(
                select(CalendarEvent).where(CalendarEvent.owner_id == emp.id)
                .execution_options(populate_existing=True)
            )).scalars()
        }
        assert set(rows) == {"internal_meeting", "study_slot", "lesson_deadline", "external_google"}
        assert rows["internal_meeting"].organizer_id == emp.id
        assert rows["internal_meeting"].meeting_url_source == "custom"
        assert rows["study_slot"].assignment_id == a.id and rows["study_slot"].lesson_id == lesson.id
        assert rows["lesson_deadline"].all_day and rows["lesson_deadline"].assignment_id == a.id
        g = rows["external_google"]
        assert (g.external_id, g.external_calendar_id, g.external_etag, g.external_ical_uid) == (
            "g1", "primary", '"123"', "g1@google.com")
        assert g.external_updated_at == at(-5)
        assert all(e.version == 1 and e.status == "confirmed" and e.organization_id == org.id
                   for e in rows.values())
        attendee = (await session.execute(
            select(CalendarEventAttendee).where(CalendarEventAttendee.event_id == meeting.id)
        )).scalar_one()
        assert (attendee.user_id, attendee.rsvp_status) == (guest.id, "tentative")

    async def test_instants_are_stored_in_utc_whatever_the_offset_they_came_in(self, session, ctx):
        moscow = timezone(timedelta(hours=3))
        event = _event(ctx["org"], ctx["emp"], timezone="Europe/Moscow",
                       start_at=datetime(2026, 10, 25, 14, 0, tzinfo=moscow),
                       end_at=datetime(2026, 10, 25, 15, 30, tzinfo=moscow))
        session.add(event)
        await session.flush()
        stored = (await session.execute(
            text("SELECT start_at AT TIME ZONE 'UTC', end_at AT TIME ZONE 'UTC', timezone "
                 "FROM calendar_events WHERE id = :id"), {"id": event.id}
        )).one()
        assert stored[0] == datetime(2026, 10, 25, 11, 0)
        assert stored[1] == datetime(2026, 10, 25, 12, 30)
        assert stored[2] == "Europe/Moscow"  # the planning zone is kept apart from the instants
        fresh = await session.get(CalendarEvent, event.id, populate_existing=True)
        assert fresh.start_at == datetime(2026, 10, 25, 11, 0, tzinfo=UTC)
        assert fresh.start_at.utcoffset() == timedelta(0)


# --------------------------------------------------------------- constraints


class TestConstraints:
    async def test_end_must_be_after_start(self, session, ctx):
        for start, end in ((at(1), at(0)), (at(0), at(0))):
            await _rejected(session, _event(ctx["org"], ctx["emp"], start_at=start, end_at=end),
                            "ck_calendar_events_range")

    async def test_unknown_type_and_status_are_refused(self, session, ctx):
        await _rejected(session, _event(ctx["org"], ctx["emp"], "birthday"), "ck_calendar_events_type")
        await _rejected(session, _event(ctx["org"], ctx["emp"], status="draft"),
                        "ck_calendar_events_status")

    async def test_all_day_needs_local_dates_and_nothing_else_may_have_them(self, session, ctx):
        org, emp = ctx["org"], ctx["emp"]
        await _rejected(session, _event(org, emp, all_day=True), "all_day_dates")
        await _rejected(session, _event(org, emp, local_date=date(2026, 10, 25),
                                        local_end_date=date(2026, 10, 26)), "all_day_dates")
        await _rejected(session, _event(org, emp, all_day=True, local_date=date(2026, 10, 25)),
                        "all_day_dates")
        for end in (date(2026, 10, 25), date(2026, 10, 24)):
            await _rejected(session, _event(org, emp, all_day=True, local_date=date(2026, 10, 25),
                                            local_end_date=end), "all_day_dates")

    async def test_a_deadline_is_an_all_day_system_item_of_an_assignment(self, session, ctx):
        org, emp, lesson, a = ctx["org"], ctx["emp"], ctx["lesson"], ctx["a"]
        base = dict(title="d", lesson_id=lesson.id, timezone="UTC")
        # no assignment
        no_assignment = _deadline(org, emp, lesson, a, date(2026, 10, 26))
        no_assignment.assignment_id = None
        await _rejected(session, no_assignment, "deadline_shape")
        # not all-day
        await _rejected(session, _event(org, emp, "lesson_deadline", assignment_id=a.id, **base),
                        "deadline_shape")
        # carries meeting data
        with_url = _deadline(org, emp, lesson, a, date(2026, 10, 26))
        with_url.meeting_url = "https://zoom.us/j/1"
        await _rejected(session, with_url, "deadline_shape")
        with_org = _deadline(org, emp, lesson, a, date(2026, 10, 26))
        with_org.organizer_id = emp.id
        await _rejected(session, with_org, "deadline_shape")

    async def test_one_deadline_per_assignment_but_slots_are_free(self, session, ctx):
        org, emp, lesson, a = ctx["org"], ctx["emp"], ctx["lesson"], ctx["a"]
        session.add(_deadline(org, emp, lesson, a, date(2026, 10, 26)))
        await session.flush()
        await _rejected(session, _deadline(org, emp, lesson, a, date(2026, 10, 27)),
                        "uq_calendar_events_deadline_assignment")
        session.add_all([
            _event(org, emp, "study_slot", assignment_id=a.id, lesson_id=lesson.id),
            _event(org, emp, "study_slot", assignment_id=a.id, lesson_id=lesson.id,
                   start_at=at(3), end_at=at(4)),
        ])
        await session.flush()  # overlapping and repeated slots are allowed

    async def test_only_meetings_have_an_organizer(self, session, ctx):
        await _rejected(
            session, _event(ctx["org"], ctx["emp"], "study_slot", organizer_id=ctx["emp"].id),
            "organizer_only_meetings")

    async def test_google_mapping_is_complete_and_unique_per_owner(self, session, ctx):
        org, emp = ctx["org"], ctx["emp"]
        await _rejected(session, _event(org, emp, "external_google", external_id="g1"),
                        "external_pair")
        await _rejected(session, _event(org, emp, external_calendar_id="primary"), "external_pair")
        await _rejected(session, _event(org, emp, "external_google"), "external_needs_id")

        mapped = dict(external_id="g1", external_calendar_id="primary")
        session.add(_event(org, emp, "external_google", **mapped))
        await session.flush()
        await _rejected(session, _event(org, emp, "external_google", **mapped),
                        "uq_calendar_events_external")
        other = await _user(session, org, "Bob")
        session.add(_event(org, other, "external_google", **mapped))  # their own copy
        await session.flush()
        # an exported platform meeting carries the same mapping
        session.add(_event(org, emp, external_id="g2", external_calendar_id="primary"))
        await session.flush()

    async def test_attendees_are_unique_per_event_and_rsvp_is_a_known_value(self, session, ctx):
        org, emp = ctx["org"], ctx["emp"]
        guest = await _user(session, org, "Bob")
        event = _event(org, emp)
        session.add(event)
        await session.flush()
        row = lambda **kw: CalendarEventAttendee(  # noqa: E731
            organization_id=org.id, event_id=event.id, user_id=guest.id, **kw)
        session.add(row())
        await session.flush()
        await _rejected(session, row(), "uq_calendar_attendee_event_user")
        other = await _user(session, org, "Eve")
        bad = CalendarEventAttendee(organization_id=org.id, event_id=event.id, user_id=other.id,
                                    rsvp_status="maybe")
        await _rejected(session, bad, "ck_calendar_event_attendees_rsvp")

    async def test_rows_follow_their_owners_and_assignments(self, session, ctx):
        org, emp, lesson, a = ctx["org"], ctx["emp"], ctx["lesson"], ctx["a"]
        guest = await _user(session, org, "Bob")
        meeting = _event(org, emp)
        session.add_all([meeting, _deadline(org, emp, lesson, a, date(2026, 10, 26)),
                         _event(org, emp, "study_slot", assignment_id=a.id, lesson_id=lesson.id)])
        await session.flush()
        session.add(CalendarEventAttendee(organization_id=org.id, event_id=meeting.id,
                                          user_id=guest.id))
        await session.flush()

        count = lambda *where: session.scalar(  # noqa: E731
            select(func.count()).select_from(CalendarEvent).where(*where))
        # Deleting the assignment takes its slot and deadline with it (no orphans,
        # and the deadline check is never violated by a SET NULL).
        await session.execute(delete(Assignment).where(Assignment.id == a.id))
        assert await count(CalendarEvent.assignment_id == a.id) == 0
        assert await count(CalendarEvent.owner_id == emp.id) == 1  # the meeting remains

        # Deleting the guest drops their RSVP row, the meeting stays.
        await session.execute(delete(User).where(User.id == guest.id))
        assert await session.scalar(select(func.count()).select_from(CalendarEventAttendee)
                                    .where(CalendarEventAttendee.event_id == meeting.id)) == 0
        assert await count(CalendarEvent.id == meeting.id) == 1
        # Deleting the owner removes their calendar.
        await session.execute(delete(User).where(User.id == emp.id))
        assert await count(CalendarEvent.owner_id == emp.id) == 0


# ------------------------------------------------------- UTC / IANA / all-day


class TestAllDay:
    def test_bounds_follow_the_zone_and_dst(self):
        assert service.all_day_bounds(date(2026, 10, 26), date(2026, 10, 27), "Europe/Moscow") == (
            datetime(2026, 10, 25, 21, 0, tzinfo=UTC), datetime(2026, 10, 26, 21, 0, tzinfo=UTC))
        # multi-day, end exclusive
        start, end = service.all_day_bounds(date(2026, 10, 26), date(2026, 10, 29), "UTC")
        assert end - start == timedelta(days=3)
        # Berlin leaves summer time on 2026-10-25: a 25-hour day; New York enters it on 2026-03-08: 23 hours.
        s, e = service.all_day_bounds(date(2026, 10, 25), date(2026, 10, 26), "Europe/Berlin")
        assert e - s == timedelta(hours=25)
        s, e = service.all_day_bounds(date(2026, 3, 8), date(2026, 3, 9), "America/New_York")
        assert e - s == timedelta(hours=23)

    @pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Pacific/Pago_Pago", "Asia/Kolkata", "UTC"])
    def test_a_local_date_never_shifts_with_the_zone(self, zone):
        event = CalendarEvent(timezone="UTC")
        service.set_all_day(event, date(2026, 10, 26), zone_name=zone)
        assert (event.local_date, event.local_end_date) == (date(2026, 10, 26), date(2026, 10, 27))
        assert event.timezone == zone
        # the instants, converted back into the zone, land on exactly that date
        from zoneinfo import ZoneInfo
        local_start = event.start_at.astimezone(ZoneInfo(zone))
        assert local_start.date() == date(2026, 10, 26) and local_start.time().isoformat() == "00:00:00"

    def test_set_all_day_validates(self):
        event = CalendarEvent(timezone="UTC")
        with pytest.raises(ValidationError):
            service.set_all_day(event, date(2026, 10, 26), date(2026, 10, 26))
        with pytest.raises(ValidationError):
            service.set_all_day(event, date(2026, 10, 26), zone_name="Mars/Base")

    async def test_a_late_evening_deadline_stays_on_its_local_day(self, session, ctx):
        """23:30 on the 25th in Moscow is 20:30Z; Auckland is already on the 26th at 09:30."""
        org, emp, lesson, a = ctx["org"], ctx["emp"], ctx["lesson"], ctx["a"]
        a.due_at = datetime(2026, 10, 25, 20, 30, tzinfo=UTC)
        await session.flush()
        row = _deadline(org, emp, lesson, a, date(2026, 10, 25), zone="Europe/Moscow")
        session.add(row)
        await session.flush()
        window = dict(start=datetime(2026, 10, 20, tzinfo=UTC), end=datetime(2026, 11, 1, tzinfo=UTC))
        for viewer_zone in ("Europe/Moscow", "Pacific/Auckland", "America/Los_Angeles", None):
            res = await service.list_events(session, user=emp, timezone=viewer_zone, **window)
            (item,) = res["items"]
            # The saved date wins over whatever zone the viewer is in.
            assert item["id"] == str(row.id)
            assert (item["local_date"], item["end_local_date"]) == ("2026-10-25", "2026-10-26")
            assert item["timezone"] == "Europe/Moscow"
            assert item["start_at"] == "2026-10-24T21:00:00Z"
            assert item["all_day"] and item["readonly"] and item["is_required"] is True

    async def test_a_stored_deadline_replaces_the_derived_one_not_duplicates_it(self, session, ctx):
        org, admin, emp, lesson, a = ctx["org"], ctx["admin"], ctx["emp"], ctx["lesson"], ctx["a"]
        a.due_at = datetime(2026, 10, 25, 20, 30, tzinfo=UTC)
        other_lesson, other = await _assignment(
            session, org, admin, emp, title="Derived",
            due_at=datetime(2026, 10, 27, 9, 0, tzinfo=UTC))
        await session.flush()
        window = dict(start=datetime(2026, 10, 20, tzinfo=UTC), end=datetime(2026, 11, 1, tzinfo=UTC))

        before = await service.list_events(session, user=emp, **window)
        assert sorted(i["id"] for i in before["items"]) == sorted(
            [f"deadline:{a.id}", f"deadline:{other.id}"])
        stored = _deadline(org, emp, lesson, a, date(2026, 10, 25))
        session.add(stored)
        await session.flush()
        after = await service.list_events(session, user=emp, **window)
        assert sorted(i["id"] for i in after["items"]) == sorted([str(stored.id), f"deadline:{other.id}"])
        assert other_lesson.id

    async def test_deadlines_of_finished_or_revoked_assignments_disappear(self, session, ctx):
        org, emp, lesson, a = ctx["org"], ctx["emp"], ctx["lesson"], ctx["a"]
        session.add(_deadline(org, emp, lesson, a, date(2026, 10, 26)))
        await session.flush()
        window = dict(start=datetime(2026, 10, 20, tzinfo=UTC), end=datetime(2026, 11, 1, tzinfo=UTC))
        assert len((await service.list_events(session, user=emp, **window))["items"]) == 1
        for status in ("completed", "revoked"):
            a.status = status
            await session.flush()
            assert (await service.list_events(session, user=emp, **window))["items"] == []

    async def test_a_stored_deadline_is_system_owned(self, session, ctx):
        org, emp, lesson, a = ctx["org"], ctx["emp"], ctx["lesson"], ctx["a"]
        row = _deadline(org, emp, lesson, a, date(2026, 10, 26))
        session.add(row)
        await session.flush()
        with pytest.raises(AuthorizationError):
            await service.update_event(session, user=emp, event_id=row.id, fields={"title": "x"})
        with pytest.raises(AuthorizationError):
            await service.cancel_event(session, user=emp, event_id=row.id)
        with pytest.raises(NotFoundError):
            await service.set_rsvp(session, user=emp, event_id=row.id, status="accepted")
        with pytest.raises(ValidationError):
            await service.create_event(session, user=emp, type="lesson_deadline", title="x",
                                       start_at=at(0), end_at=at(1))

    async def test_a_multi_day_all_day_event_overlaps_every_day_it_covers(self, session, ctx):
        org, emp = ctx["org"], ctx["emp"]
        trip = _event(org, emp, "external_google", title="Trip", external_id="t1",
                      external_calendar_id="primary")
        service.set_all_day(trip, date(2026, 10, 26), date(2026, 10, 29), "Europe/Moscow")
        session.add(trip)
        await session.flush()

        def day(d):
            return dict(start=datetime(2026, 10, d, tzinfo=UTC), end=datetime(2026, 10, d + 1, tzinfo=UTC))

        # UTC days 26, 27, 28 are covered (the trip starts at 21:00Z on the 25th)
        for d in (25, 26, 27, 28):
            assert len((await service.list_events(session, user=emp, **day(d)))["items"]) == 1, d
        assert (await service.list_events(session, user=emp, **day(29)))["items"] == []
        item = (await service.list_events(session, user=emp, **day(26)))["items"][0]
        assert (item["local_date"], item["end_local_date"]) == ("2026-10-26", "2026-10-29")


# ---------------------------------------------------------------- ranges


class TestRangeOverlap:
    async def test_window_is_half_open_in_both_directions(self, session, ctx):
        org, emp = ctx["org"], ctx["emp"]
        cases = {
            "ends exactly at window start": (at(-2), at(0)),
            "starts exactly at window end": (at(2), at(3)),
            "starts before, ends inside": (at(-1), at(0.5)),
            "starts inside, ends after": (at(1.5), at(3)),
            "contains the window": (at(-5), at(5)),
            "inside": (at(0.5), at(1)),
            "far before": (at(-30), at(-20)),
            "far after": (at(30), at(31)),
            "one minute inside the start": (at(-1), at(0) + timedelta(minutes=1)),
        }
        ids = {}
        for name, (s, e) in cases.items():
            event = _event(org, emp, title=name, start_at=s, end_at=e)
            session.add(event)
            await session.flush()
            ids[str(event.id)] = name
        res = await service.list_events(session, user=emp, start=at(0), end=at(2))
        assert {ids[i["id"]] for i in res["items"]} == {
            "starts before, ends inside", "starts inside, ends after", "contains the window",
            "inside", "one minute inside the start"}

    async def test_the_grid_query_can_use_the_owner_window_index(self, session, ctx):
        indexes = {row[0]: row[1] for row in await session.execute(text(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'calendar_events'"))}
        assert "(organization_id, owner_id, start_at)" in indexes["ix_calendar_events_owner_window"]
        assert "(organization_id, start_at, end_at)" in indexes["ix_calendar_events_window"]
        for name in ("uq_calendar_events_external", "uq_calendar_events_client_request",
                     "uq_calendar_events_deadline_assignment"):
            assert "UNIQUE" in indexes[name] and "WHERE" in indexes[name]
        assert "ix_calendar_attendees_user" in {
            r[0] for r in await session.execute(text(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'calendar_event_attendees'"))}

        await session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(r[0] for r in await session.execute(text(
            "EXPLAIN SELECT id FROM calendar_events WHERE organization_id = :o AND owner_id = :u "
            "AND start_at < :e AND end_at > :s"), {"o": ctx["org"].id, "u": ctx["emp"].id,
                                                   "s": at(0), "e": at(2)}))
        assert "ix_calendar_events" in plan, plan


# ------------------------------------------------------------- migrations


def _db_urls() -> tuple[str, str, str]:
    """(admin url, async url, sync url) of a scratch database for migration tests."""
    base = os.environ["DATABASE_URL"]
    prefix = base.rsplit("/", 1)[0]
    name = f"edtech_mig_{uuid.uuid4().hex[:8]}"
    return (prefix.replace("+asyncpg", "") + "/postgres", f"{prefix}/{name}",
            f"{prefix.replace('+asyncpg', '+psycopg2')}/{name}")


def _alembic(async_url: str, *args: str) -> None:
    env = {**os.environ, "DATABASE_URL": async_url}
    done = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stderr[-2000:]


class TestMigrations:
    def test_upgrade_downgrade_upgrade_with_data(self, migrated_db):
        import psycopg2
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from app.lessons.models import Lesson, LessonVersion
        from app.organizations.models import Organization

        admin_url, async_url, sync_url = _db_urls()
        db = async_url.rsplit("/", 1)[1]
        conn = psycopg2.connect(admin_url)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE {db}")
        engine = None
        try:
            _alembic(async_url, "upgrade", "head")
            engine = create_engine(sync_url)

            def constraints() -> set[str]:
                with engine.connect() as c:
                    return {r[0] for r in c.execute(text(
                        "SELECT conname FROM pg_constraint WHERE conrelid = 'calendar_events'::regclass"))}

            def columns() -> set[str]:
                with engine.connect() as c:
                    return {r[0] for r in c.execute(text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'calendar_events'"))}

            assert {
                "ck_calendar_events_range", "ck_calendar_events_type", "ck_calendar_events_status",
                "ck_calendar_events_all_day_dates", "ck_calendar_events_deadline_shape",
                "ck_calendar_events_organizer_only_meetings", "ck_calendar_events_external_pair",
                "ck_calendar_events_external_needs_id",
            } <= constraints()
            assert {"local_date", "local_end_date", "external_ical_uid", "external_updated_at",
                    "client_request_id", "external_etag"} <= columns()

            # data of every type
            with Session(engine) as s:
                s.execute(text(
                    "INSERT INTO roles (id, code, description, created_at, updated_at) VALUES "
                    "(gen_random_uuid(), 'admin', 'a', now(), now()), "
                    "(gen_random_uuid(), 'employee', 'e', now(), now()) ON CONFLICT (code) DO NOTHING"))
                org = Organization(name="M", slug=f"m-{uuid.uuid4().hex[:8]}", status="active")
                s.add(org)
                s.flush()
                user = User(organization_id=org.id, email="m@x.local", first_name="M",
                                 last_name="U", status="active", role_code="employee")
                lesson = Lesson(organization_id=org.id, title="L", status="published")
                s.add_all([user, lesson])
                s.flush()
                version = LessonVersion(lesson_id=lesson.id, version_number=1, title="L",
                                        status="published")
                s.add(version)
                s.flush()
                assignment = Assignment(organization_id=org.id, employee_id=user.id,
                                        lesson_id=lesson.id, lesson_version_id=version.id)
                s.add(assignment)
                s.flush()
                deadline = CalendarEvent(organization_id=org.id, owner_id=user.id,
                                         type="lesson_deadline", title="D", lesson_id=lesson.id,
                                         assignment_id=assignment.id, timezone="UTC")
                service.set_all_day(deadline, date(2026, 10, 26))
                s.add_all([
                    deadline,
                    CalendarEvent(organization_id=org.id, owner_id=user.id, organizer_id=user.id,
                                  type="internal_meeting", title="M", start_at=at(0), end_at=at(1),
                                  timezone="UTC"),
                    CalendarEvent(organization_id=org.id, owner_id=user.id, type="study_slot",
                                  title="S", assignment_id=assignment.id, lesson_id=lesson.id,
                                  start_at=at(2), end_at=at(3), timezone="UTC"),
                    CalendarEvent(organization_id=org.id, owner_id=user.id, type="external_google",
                                  title="G", external_id="g", external_calendar_id="primary",
                                  start_at=at(4), end_at=at(5), timezone="UTC"),
                ])
                s.commit()

            def types() -> list[str]:
                with engine.connect() as c:
                    return sorted(r[0] for r in c.execute(text("SELECT type FROM calendar_events")))

            assert types() == ["external_google", "internal_meeting", "lesson_deadline", "study_slot"]

            # roll back the storage revision: deadline rows cannot exist there, the rest stay
            _alembic(async_url, "downgrade", "dd4e5f6a7b8c")
            assert types() == ["external_google", "internal_meeting", "study_slot"]
            assert not {"local_date", "local_end_date", "external_ical_uid"} & columns()
            assert "ck_calendar_events_all_day_dates" not in constraints()
            with pytest.raises(Exception, match="ck_calendar_events_type"):
                with engine.begin() as c:
                    c.execute(text(
                        "INSERT INTO calendar_events (id, organization_id, owner_id, type, title, "
                        "start_at, end_at, timezone, all_day, version, status, created_at, updated_at) "
                        "SELECT gen_random_uuid(), organization_id, owner_id, 'lesson_deadline', 'x', "
                        "now(), now() + interval '1 hour', 'UTC', false, 1, 'confirmed', now(), now() "
                        "FROM calendar_events LIMIT 1"))

            # and all the way down: the calendar tables are gone
            _alembic(async_url, "downgrade", "cc3d4e5f6a7b")
            with engine.connect() as c:
                assert c.execute(text("SELECT to_regclass('calendar_events')")).scalar() is None

            # forward again from scratch
            _alembic(async_url, "upgrade", "head")
            assert "ck_calendar_events_deadline_shape" in constraints()
        finally:
            if engine is not None:
                engine.dispose()
            with conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
            conn.close()
