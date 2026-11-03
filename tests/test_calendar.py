"""Corporate calendar (docs/AGENTS.md §24)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import delete, func, select

from app.api.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.assignments.models import Assignment
from app.auth.jwt_auth import create_access_token
from app.calendar import service
from app.calendar.freebusy import get_free_busy, merge_intervals
from app.calendar.models import CalendarEvent, CalendarEventAttendee
from app.departments.models import Department
from app.events.models import OutboxEvent
from app.infrastructure.db.engine import dispose_engine, get_session_factory
from app.lessons.service import add_block, create_lesson, publish_lesson
from app.notifications.models import EmailTask
from app.organizations.models import Organization
from app.users.models import User

T0 = datetime(2026, 10, 25, 11, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


async def _user(session, organization, name="Emp", role="employee", department=None):
    user = User(
        organization_id=organization.id,
        email=f"{name.lower()}-{uuid.uuid4().hex[:8]}@test.local",
        first_name=name,
        last_name="Worker",
        status="active",
        role_code=role,
        department_id=department.id if department else None,
    )
    session.add(user)
    await session.flush()
    return user


async def _lesson(session, organization, admin, *, title="Cloud basics"):
    lesson = await create_lesson(
        session, organization_id=organization.id, actor_id=admin.id, title=title
    )
    await session.flush()
    await add_block(
        session, organization_id=organization.id, actor_id=admin.id,
        lesson_id=lesson.id, block_type="text", payload={"content": "<p>" + "x" * 3000 + "</p>"},
    )
    version = await publish_lesson(
        session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id
    )
    return lesson, version


async def _assign(session, organization, admin, employee, lesson, version, **kw):
    assignment = Assignment(
        organization_id=organization.id, employee_id=employee.id, lesson_id=lesson.id,
        lesson_version_id=version.id, assigned_by=admin.id,
        is_required=kw.pop("required", True), status=kw.pop("status", "assigned"), **kw,
    )
    session.add(assignment)
    await session.flush()
    return assignment


async def _meeting(session, organizer, attendees=(), **kw):
    return await service.create_event(
        session,
        user=organizer,
        type="internal_meeting",
        title=kw.pop("title", "Sync"),
        start_at=kw.pop("start_at", at(0)),
        end_at=kw.pop("end_at", at(1)),
        attendee_ids=[u.id for u in attendees],
        **kw,
    )


async def _emails(session, template=None):
    query = select(EmailTask)
    if template:
        query = query.where(EmailTask.template == template)
    return list((await session.execute(query)).scalars())


@pytest.fixture
async def team(session, organization, admin):
    return {
        "org": organization,
        "admin": admin,
        "ann": await _user(session, organization, "Ann"),
        "bob": await _user(session, organization, "Bob"),
        "eve": await _user(session, organization, "Eve"),
    }


class TestPureHelpers:
    def test_merge_intervals_joins_clips_and_drops(self):
        merged = merge_intervals(
            [(at(0), at(1)), (at(1), at(2)), (at(1.5), at(3)), (at(5), at(6)), (at(-3), at(-2))],
            at(0.5), at(5.5),
        )
        assert merged == [(at(0.5), at(3)), (at(5), at(5.5))]

    def test_deadline_cell_uses_the_viewers_local_date(self):
        due = datetime(2026, 10, 25, 22, 30, tzinfo=UTC)
        day, start, end = service.deadline_bounds(due, "Europe/Moscow")
        assert day.isoformat() == "2026-10-26"
        assert start == datetime(2026, 10, 25, 21, 0, tzinfo=UTC)
        assert end - start == timedelta(days=1)
        # The same instant is still the 25th in UTC and in New York.
        assert service.deadline_bounds(due, "UTC")[0].isoformat() == "2026-10-25"
        assert service.deadline_bounds(due, "America/New_York")[0].isoformat() == "2026-10-25"

    def test_deadline_cell_across_a_dst_change_is_23_or_25_hours(self):
        due = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)  # CET ends 2026-10-25
        _, start, end = service.deadline_bounds(due, "Europe/Berlin")
        assert end - start == timedelta(hours=25)

    def test_timezone_validation(self):
        assert service.parse_zone(None) == "UTC"
        assert service.parse_zone("Europe/Moscow") == "Europe/Moscow"
        for bad in ("Mars/Olympus", "", "../etc/passwd"):
            with pytest.raises(ValidationError):
                service.parse_zone(bad)

    def test_slot_length_rounds_up_and_has_a_default(self):
        assert service.slot_minutes(61) == 2
        assert service.slot_minutes(900) == 15
        assert service.slot_minutes(None) == 15


class TestCreateMeeting:
    async def test_invites_colleagues_and_queues_mail_for_invitees_only(self, session, team):
        ann, bob, eve = team["ann"], team["bob"], team["eve"]
        event = await _meeting(session, ann, [bob, eve], title="Разбор урока")

        assert event["type"] == "internal_meeting" and event["version"] == 1
        assert event["organizer_id"] == str(ann.id)
        rsvp = {a["user_id"]: a["rsvp_status"] for a in event["attendees"]}
        assert rsvp == {str(ann.id): "accepted", str(bob.id): "needs_action", str(eve.id): "needs_action"}
        assert event["my_rsvp"] == "accepted"

        mails = await _emails(session, "calendar_invitation")
        assert {m.recipient_email for m in mails} == {bob.email, eve.email}
        assert all(m.payload["title"] == "Разбор урока" for m in mails)

    async def test_outbox_and_audit_carry_no_title_or_description(self, session, team):
        ann = team["ann"]
        event = await _meeting(session, ann, title="Увольнение Иванова", description="секрет")
        outbox = (
            await session.execute(
                select(OutboxEvent).where(
                    OutboxEvent.event_type == "calendar.event_created",
                    OutboxEvent.aggregate_id == uuid.UUID(event["id"]),
                )
            )
        ).scalar_one()
        assert outbox.organization_id == ann.organization_id and outbox.actor_id == ann.id
        blob = str(outbox.payload)
        assert "Увольнение" not in blob and "секрет" not in blob

        from app.audit.models import AuditRecord

        audits = (
            await session.execute(
                select(AuditRecord).where(AuditRecord.target_id == uuid.UUID(event["id"]))
            )
        ).scalars()
        assert "Увольнение" not in str([(a.changes, a.metadata_json) for a in audits])

    async def test_department_expands_to_active_subtree_members(self, session, team):
        org = team["org"]
        root = Department(organization_id=org.id, name="HQ", path="/x/", depth=0)
        session.add(root)
        await session.flush()
        root.path = f"/{root.id}/"
        child = Department(organization_id=org.id, name="Dev", path="/tmp/", depth=1, parent_id=root.id)
        session.add(child)
        await session.flush()
        child.path = f"{root.path}{child.id}/"
        dev = await _user(session, org, "Dev", department=child)
        blocked = await _user(session, org, "Blocked", department=child)
        blocked.status = "blocked"
        outsider = team["bob"]
        await session.flush()

        event = await _meeting(session, team["ann"], department_id=root.id)
        ids = {a["user_id"] for a in event["attendees"]}
        assert ids == {str(team["ann"].id), str(dev.id)}
        assert str(outsider.id) not in ids and str(blocked.id) not in ids
        assert event["department_id"] == str(root.id)

    async def test_foreign_tenant_attendee_or_department_is_not_found(
        self, session, team, other_organization
    ):
        stranger = await _user(session, other_organization, "Stranger")
        with pytest.raises(NotFoundError):
            await _meeting(session, team["ann"], [stranger])
        foreign_dept = Department(organization_id=other_organization.id, name="X", path="/f/", depth=0)
        session.add(foreign_dept)
        await session.flush()
        with pytest.raises(NotFoundError):
            await _meeting(session, team["ann"], department_id=foreign_dept.id)

    async def test_google_meet_and_custom_link_exclude_each_other(self, session, team):
        ann = team["ann"]
        with pytest.raises(ValidationError) as exc:
            await _meeting(
                session, ann, auto_create_google_meet=True,
                custom_meeting_url="https://telemost.yandex.ru/j/1",
            )
        assert exc.value.errors[0]["code"] == "MEETING_LINK_CONFLICT"

        custom = await _meeting(session, ann, custom_meeting_url="https://telemost.yandex.ru/j/1")
        assert custom["meeting_url_source"] == "custom" and custom["conference_status"] is None

        meet = await _meeting(session, ann, auto_create_google_meet=True)
        assert meet["meeting_url"] is None and meet["conference_status"] == "pending"

    @pytest.mark.parametrize(
        "url", ["http://zoom.us/j/1", "javascript:alert(1)", "https://", "https://a b.com", "https://u:p@x.com/"]
    )
    async def test_meeting_link_must_be_a_plain_https_url(self, session, team, url):
        with pytest.raises(ValidationError):
            await _meeting(session, team["ann"], custom_meeting_url=url)

    async def test_validation(self, session, team):
        ann = team["ann"]
        with pytest.raises(ValidationError):
            await _meeting(session, ann, title="   ")
        with pytest.raises(ValidationError):
            await _meeting(session, ann, start_at=at(2), end_at=at(1))
        with pytest.raises(ValidationError):
            await _meeting(session, ann, end_at=at(0) + timedelta(days=8))
        with pytest.raises(ValidationError):
            await _meeting(session, ann, timezone="Nowhere/Land")
        with pytest.raises(ValidationError):
            await service.create_event(session, user=ann, type="internal_meeting", title="x", start_at=at(0), end_at=None)
        with pytest.raises(ValidationError):
            await service.create_event(session, user=ann, type="lesson_deadline", title="x", start_at=at(0), end_at=at(1))

    async def test_repeated_request_with_same_client_request_id_creates_one_event(
        self, session, team
    ):
        ann, bob = team["ann"], team["bob"]
        first = await _meeting(session, ann, [bob], client_request_id="drop-1")
        again = await _meeting(session, ann, [bob], client_request_id="drop-1")
        assert again["id"] == first["id"]
        count = (await session.execute(select(func.count()).select_from(CalendarEvent))).scalar_one()
        assert count == 1
        assert len(await _emails(session, "calendar_invitation")) == 1
        # The key is per author.
        other = await _meeting(session, bob, client_request_id="drop-1")
        assert other["id"] != first["id"]


class TestStudySlot:
    async def test_defaults_to_the_lesson_duration_and_links_the_assignment(self, session, team):
        org, admin, ann = team["org"], team["admin"], team["ann"]
        lesson, version = await _lesson(session, org, admin)
        assert version.duration_seconds and version.duration_seconds > 60
        assignment = await _assign(session, org, admin, ann, lesson, version)

        soon = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
        slot = await service.create_event(
            session, user=ann, type="study_slot", lesson_id=lesson.id, start_at=soon, end_at=None
        )
        minutes = service.slot_minutes(version.duration_seconds)
        assert slot["end_at"] == service.iso_utc(soon + timedelta(minutes=minutes))
        assert slot["title"] == "Cloud basics"
        assert slot["lesson_id"] == str(lesson.id) and slot["assignment_id"] == str(assignment.id)
        assert slot["attendees"] == [] and slot["organizer_id"] is None

        panel = await service.list_study_lessons(session, user=ann)
        assert [p["next_slot_start_at"] for p in panel] == [service.iso_utc(soon)]

    async def test_explicit_end_wins(self, session, team):
        org, admin, ann = team["org"], team["admin"], team["ann"]
        lesson, version = await _lesson(session, org, admin)
        await _assign(session, org, admin, ann, lesson, version)
        slot = await service.create_event(
            session, user=ann, type="study_slot", lesson_id=lesson.id, start_at=at(0), end_at=at(2)
        )
        assert slot["end_at"] == service.iso_utc(at(2))

    async def test_only_own_open_assignments_can_be_scheduled(self, session, team):
        org, admin, ann, bob = team["org"], team["admin"], team["ann"], team["bob"]
        lesson, version = await _lesson(session, org, admin)
        done = await _assign(session, org, admin, bob, lesson, version, status="completed")
        revoked_lesson, revoked_version = await _lesson(session, org, admin, title="Other")
        await _assign(session, org, admin, bob, revoked_lesson, revoked_version, status="revoked")
        await _assign(session, org, admin, ann, revoked_lesson, revoked_version)

        for kwargs in (
            {"lesson_id": lesson.id},                          # not assigned to ann
            {"assignment_id": done.id},                         # someone else's
            {"lesson_id": uuid.uuid4()},                        # unknown
        ):
            with pytest.raises(NotFoundError):
                await service.create_event(
                    session, user=ann, type="study_slot", start_at=at(0), end_at=None, **kwargs
                )
        with pytest.raises(NotFoundError):  # finished
            await service.create_event(
                session, user=bob, type="study_slot", lesson_id=lesson.id, start_at=at(0), end_at=None
            )
        with pytest.raises(ValidationError):  # which lesson?
            await service.create_event(session, user=ann, type="study_slot", start_at=at(0), end_at=None)

    async def test_a_slot_is_personal(self, session, team):
        org, admin, ann, bob = team["org"], team["admin"], team["ann"], team["bob"]
        lesson, version = await _lesson(session, org, admin)
        await _assign(session, org, admin, ann, lesson, version)
        with pytest.raises(ValidationError):
            await service.create_event(
                session, user=ann, type="study_slot", lesson_id=lesson.id, start_at=at(0),
                end_at=None, attendee_ids=[bob.id],
            )

    async def test_panel_lists_open_lessons_by_deadline_and_hides_others(self, session, team):
        org, admin, ann = team["org"], team["admin"], team["ann"]
        later, later_v = await _lesson(session, org, admin, title="Later")
        soon, soon_v = await _lesson(session, org, admin, title="Soon")
        nodue, nodue_v = await _lesson(session, org, admin, title="No due")
        done, done_v = await _lesson(session, org, admin, title="Done")
        now = datetime.now(UTC)
        await _assign(session, org, admin, ann, later, later_v, due_at=now + timedelta(days=9))
        await _assign(session, org, admin, ann, soon, soon_v, due_at=now - timedelta(days=1))
        await _assign(session, org, admin, ann, nodue, nodue_v)
        await _assign(session, org, admin, ann, done, done_v, status="completed")

        panel = await service.list_study_lessons(session, user=ann)
        assert [p["title"] for p in panel] == ["Soon", "Later", "No due"]
        assert panel[0]["overdue"] is True and panel[1]["overdue"] is False
        assert all(p["default_slot_minutes"] >= 1 for p in panel)


class TestReadingTheCalendar:
    async def test_each_person_sees_only_their_own_and_invited_events(self, session, team):
        ann, bob, eve = team["ann"], team["bob"], team["eve"]
        shared = await _meeting(session, ann, [bob], title="Shared")
        alone = await _meeting(session, eve, title="Eve alone", start_at=at(0), end_at=at(1))

        def ids(res):
            return {i["id"] for i in res["items"]}

        window = dict(start=at(-1), end=at(3))
        assert ids(await service.list_events(session, user=ann, **window)) == {shared["id"]}
        assert ids(await service.list_events(session, user=bob, **window)) == {shared["id"]}
        assert ids(await service.list_events(session, user=eve, **window)) == {alone["id"]}
        # An administrator has no special view of other people's meetings.
        assert ids(await service.list_events(session, user=team["admin"], **window)) == set()

    async def test_window_is_half_open_and_cancelled_events_disappear(self, session, team):
        ann = team["ann"]
        before = await _meeting(session, ann, start_at=at(-2), end_at=at(0), title="ends at start")
        inside = await _meeting(session, ann, start_at=at(0), end_at=at(1), title="inside")
        after = await _meeting(session, ann, start_at=at(2), end_at=at(3), title="starts at end")
        res = await service.list_events(session, user=ann, start=at(0), end=at(2))
        assert [i["id"] for i in res["items"]] == [inside["id"]]
        assert before and after

        await service.cancel_event(session, user=ann, event_id=uuid.UUID(inside["id"]))
        assert (await service.list_events(session, user=ann, start=at(0), end=at(2)))["items"] == []

    async def test_window_limits(self, session, team):
        ann = team["ann"]
        with pytest.raises(ValidationError):
            await service.list_events(session, user=ann, start=at(1), end=at(0))
        with pytest.raises(ValidationError):
            await service.list_events(session, user=ann, start=at(0), end=at(0) + timedelta(days=400))

    async def test_google_cache_is_visible_to_its_owner_only(self, session, team):
        ann, bob = team["ann"], team["bob"]
        session.add(
            CalendarEvent(
                organization_id=ann.organization_id, owner_id=ann.id, type="external_google",
                title="Врач", description="private", start_at=at(0), end_at=at(1), timezone="UTC",
                external_id="g1", external_calendar_id="primary",
            )
        )
        await session.flush()
        window = dict(start=at(-1), end=at(2))
        mine = await service.list_events(session, user=ann, **window)
        assert [(i["title"], i["readonly"]) for i in mine["items"]] == [("Врач", True)]
        assert (await service.list_events(session, user=bob, **window))["items"] == []
        assert (await service.list_events(session, user=team["admin"], **window))["items"] == []

    async def test_deadlines_are_all_day_items_on_the_local_date(self, session, team):
        org, admin, ann = team["org"], team["admin"], team["ann"]
        lesson, version = await _lesson(session, org, admin, title="Охрана труда")
        due = datetime(2026, 10, 25, 22, 30, tzinfo=UTC)
        assignment = await _assign(session, org, admin, ann, lesson, version, due_at=due, required=False)
        done_lesson, done_version = await _lesson(session, org, admin, title="Finished")
        await _assign(session, org, admin, ann, done_lesson, done_version, due_at=due, status="completed")

        window = dict(start=datetime(2026, 10, 20, tzinfo=UTC), end=datetime(2026, 11, 5, tzinfo=UTC))
        moscow = await service.list_events(session, user=ann, timezone="Europe/Moscow", **window)
        (item,) = moscow["items"]
        assert item["id"] == f"deadline:{assignment.id}"
        assert item["type"] == "lesson_deadline" and item["all_day"] and item["readonly"]
        assert item["local_date"] == "2026-10-26" and item["title"] == "Охрана труда"
        assert item["is_required"] is False  # optional ones are shown too, flagged
        assert item["start_at"] == "2026-10-25T21:00:00Z"
        assert item["assignment_id"] == str(assignment.id)

        utc = await service.list_events(session, user=ann, **window)
        assert utc["items"][0]["local_date"] == "2026-10-25"

        # Not visible to colleagues.
        assert (await service.list_events(session, user=team["bob"], **window))["items"] == []

    async def test_a_missed_deadline_stays_on_its_day(self, session, team):
        org, admin, ann = team["org"], team["admin"], team["ann"]
        lesson, version = await _lesson(session, org, admin)
        await _assign(session, org, admin, ann, lesson, version, due_at=at(0), status="expired")
        res = await service.list_events(session, user=ann, start=at(-24), end=at(24))
        assert [i["assignment_status"] for i in res["items"]] == ["expired"]

    async def test_administrator_sees_an_employees_deadlines_only(self, session, team, other_organization):
        org, admin, ann = team["org"], team["admin"], team["ann"]
        lesson, version = await _lesson(session, org, admin)
        await _assign(session, org, admin, ann, lesson, version, due_at=at(0))
        await _meeting(session, ann, title="Private 1:1")
        window = dict(start=at(-24), end=at(24))

        res = await service.list_employee_deadlines(session, admin=admin, employee_id=ann.id, **window)
        assert [i["type"] for i in res["items"]] == ["lesson_deadline"]

        with pytest.raises(AuthorizationError):
            await service.list_employee_deadlines(session, admin=team["bob"], employee_id=ann.id, **window)
        manager = await _user(session, org, "Manager", role="department_manager")
        with pytest.raises(AuthorizationError):  # department scope not agreed yet
            await service.list_employee_deadlines(session, admin=manager, employee_id=ann.id, **window)
        foreign = await _user(session, other_organization, "Foreign")
        with pytest.raises(NotFoundError):
            await service.list_employee_deadlines(session, admin=admin, employee_id=foreign.id, **window)

    async def test_people_search_is_tenant_scoped(self, session, team, other_organization):
        ann = team["ann"]
        await _user(session, other_organization, "Bobby")
        found = await service.search_people(session, user=ann, query="bob")
        assert [p["name"] for p in found] == ["Bob Worker"]
        assert ann.email not in [p["email"] for p in await service.search_people(session, user=ann)]
        # LIKE wildcards are literal.
        assert await service.search_people(session, user=ann, query="%") == []


class TestChangingAndCancelling:
    async def test_only_the_organizer_edits_and_outsiders_cannot_even_see_it(self, session, team):
        ann, bob, eve = team["ann"], team["bob"], team["eve"]
        event = await _meeting(session, ann, [bob])
        eid = uuid.UUID(event["id"])
        with pytest.raises(AuthorizationError):
            await service.update_event(session, user=bob, event_id=eid, fields={"title": "Mine now"})
        with pytest.raises(AuthorizationError):
            await service.cancel_event(session, user=bob, event_id=eid)
        with pytest.raises(NotFoundError):
            await service.update_event(session, user=eve, event_id=eid, fields={"title": "x"})

    async def test_moving_resets_answers_bumps_version_and_notifies(self, session, team):
        ann, bob, eve = team["ann"], team["bob"], team["eve"]
        event = await _meeting(session, ann, [bob, eve])
        eid = uuid.UUID(event["id"])
        await service.set_rsvp(session, user=bob, event_id=eid, status="accepted")
        await service.set_rsvp(session, user=eve, event_id=eid, status="declined")

        moved = await service.update_event(
            session, user=ann, event_id=eid, fields={"start_at": at(3), "expected_version": 1}
        )
        assert moved["version"] == 2
        # Only start_at: the event is moved and keeps its length.
        assert (moved["start_at"], moved["end_at"]) == (service.iso_utc(at(3)), service.iso_utc(at(4)))
        rsvp = {a["user_id"]: a["rsvp_status"] for a in moved["attendees"]}
        assert rsvp[str(ann.id)] == "accepted"
        assert rsvp[str(bob.id)] == rsvp[str(eve.id)] == "needs_action"
        updated = await _emails(session, "calendar_updated")
        assert {m.recipient_email for m in updated} == {bob.email, eve.email}

    async def test_only_end_at_resizes(self, session, team):
        event = await _meeting(session, team["ann"])
        resized = await service.update_event(
            session, user=team["ann"], event_id=uuid.UUID(event["id"]), fields={"end_at": at(2)}
        )
        assert (resized["start_at"], resized["end_at"]) == (service.iso_utc(at(0)), service.iso_utc(at(2)))

    async def test_stale_version_is_a_conflict_and_changes_nothing(self, session, team):
        ann = team["ann"]
        event = await _meeting(session, ann)
        eid = uuid.UUID(event["id"])
        await service.update_event(session, user=ann, event_id=eid, fields={"title": "v2"})
        with pytest.raises(ConflictError) as exc:
            await service.update_event(
                session, user=ann, event_id=eid, fields={"title": "stale", "expected_version": 1}
            )
        assert exc.value.errors[0]["code"] == "VERSION_CONFLICT"
        (stored,) = (await service.list_events(session, user=ann, start=at(-1), end=at(2)))["items"]
        assert stored["title"] == "v2" and stored["version"] == 2

    async def test_attendees_are_replaced_and_each_side_is_told(self, session, team):
        ann, bob, eve = team["ann"], team["bob"], team["eve"]
        event = await _meeting(session, ann, [bob])
        eid = uuid.UUID(event["id"])
        await service.set_rsvp(session, user=bob, event_id=eid, status="accepted")
        out = await service.update_event(
            session, user=ann, event_id=eid, fields={"attendee_ids": [eve.id]}
        )
        assert {a["user_id"] for a in out["attendees"]} == {str(ann.id), str(eve.id)}
        invitations = {m.recipient_email for m in await _emails(session, "calendar_invitation")}
        assert invitations == {bob.email, eve.email}  # bob: first time, eve: added
        assert {m.recipient_email for m in await _emails(session, "calendar_cancelled")} == {bob.email}
        # bob no longer sees it
        assert (await service.list_events(session, user=bob, start=at(-1), end=at(2)))["items"] == []

    async def test_switching_the_link_keeps_the_two_modes_exclusive(self, session, team):
        ann = team["ann"]
        event = await _meeting(session, ann, custom_meeting_url="https://zoom.us/j/1")
        eid = uuid.UUID(event["id"])
        meet = await service.update_event(
            session, user=ann, event_id=eid, fields={"auto_create_google_meet": True}
        )
        assert meet["meeting_url"] is None and meet["conference_status"] == "pending"
        back = await service.update_event(
            session, user=ann, event_id=eid, fields={"custom_meeting_url": "https://zoom.us/j/2"}
        )
        assert back["meeting_url"] == "https://zoom.us/j/2" and back["conference_status"] is None

    async def test_study_slot_moves_but_has_no_attendees(self, session, team):
        org, admin, ann, bob = team["org"], team["admin"], team["ann"], team["bob"]
        lesson, version = await _lesson(session, org, admin)
        await _assign(session, org, admin, ann, lesson, version)
        slot = await service.create_event(
            session, user=ann, type="study_slot", lesson_id=lesson.id, start_at=at(0), end_at=None
        )
        sid = uuid.UUID(slot["id"])
        moved = await service.update_event(session, user=ann, event_id=sid, fields={"start_at": at(5)})
        assert moved["start_at"] == service.iso_utc(at(5))
        with pytest.raises(ValidationError):
            await service.update_event(session, user=ann, event_id=sid, fields={"attendee_ids": [bob.id]})
        with pytest.raises(NotFoundError):
            await service.update_event(session, user=bob, event_id=sid, fields={"title": "x"})

    async def test_cancel_is_soft_idempotent_and_tells_the_others(self, session, team):
        ann, bob = team["ann"], team["bob"]
        event = await _meeting(session, ann, [bob])
        eid = uuid.UUID(event["id"])
        await service.cancel_event(session, user=ann, event_id=eid)
        await service.cancel_event(session, user=ann, event_id=eid)

        row = await session.get(CalendarEvent, eid)
        assert row.status == "cancelled" and row.cancelled_at and row.version == 2
        assert [m.recipient_email for m in await _emails(session, "calendar_cancelled")] == [bob.email]
        with pytest.raises(ConflictError):
            await service.set_rsvp(session, user=bob, event_id=eid, status="accepted")
        with pytest.raises(ConflictError):
            await service.update_event(session, user=ann, event_id=eid, fields={"title": "x"})

    async def test_google_events_are_read_only(self, session, team):
        ann = team["ann"]
        ext = CalendarEvent(
            organization_id=ann.organization_id, owner_id=ann.id, type="external_google",
            title="g", start_at=at(0), end_at=at(1), timezone="UTC", external_id="g1",
            external_calendar_id="primary",
        )
        session.add(ext)
        await session.flush()
        with pytest.raises(AuthorizationError):
            await service.update_event(session, user=ann, event_id=ext.id, fields={"title": "x"})
        with pytest.raises(AuthorizationError):
            await service.cancel_event(session, user=ann, event_id=ext.id)


class TestRsvp:
    async def test_invitee_answers_and_can_change_their_mind(self, session, team):
        ann, bob = team["ann"], team["bob"]
        event = await _meeting(session, ann, [bob])
        eid = uuid.UUID(event["id"])
        for status in ("tentative", "declined", "accepted"):
            out = await service.set_rsvp(session, user=bob, event_id=eid, status=status)
            assert out["my_rsvp"] == status
        row = (
            await session.execute(
                select(CalendarEventAttendee).where(
                    CalendarEventAttendee.event_id == eid, CalendarEventAttendee.user_id == bob.id
                )
            )
        ).scalar_one()
        assert row.rsvp_status == "accepted" and row.responded_at is not None
        # Same answer again: nothing new is recorded.
        before = (
            await session.execute(
                select(func.count()).select_from(OutboxEvent).where(
                    OutboxEvent.event_type == "calendar.rsvp_responded"
                )
            )
        ).scalar_one()
        await service.set_rsvp(session, user=bob, event_id=eid, status="accepted")
        after = (
            await session.execute(
                select(func.count()).select_from(OutboxEvent).where(
                    OutboxEvent.event_type == "calendar.rsvp_responded"
                )
            )
        ).scalar_one()
        assert before == after == 3

    async def test_only_invitees_can_answer(self, session, team, other_organization):
        org, admin, ann, bob, eve = team["org"], team["admin"], team["ann"], team["bob"], team["eve"]
        event = await _meeting(session, ann, [bob])
        eid = uuid.UUID(event["id"])
        for outsider in (eve, admin, await _user(session, other_organization, "Foreign")):
            with pytest.raises(NotFoundError):
                await service.set_rsvp(session, user=outsider, event_id=eid, status="accepted")
        lesson, version = await _lesson(session, org, admin)
        await _assign(session, org, admin, ann, lesson, version)
        slot = await service.create_event(
            session, user=ann, type="study_slot", lesson_id=lesson.id, start_at=at(0), end_at=None
        )
        with pytest.raises(NotFoundError):
            await service.set_rsvp(session, user=ann, event_id=uuid.UUID(slot["id"]), status="accepted")


class TestFreeBusy:
    async def test_collects_own_meetings_slots_invitations_and_google_as_bare_intervals(
        self, session, team
    ):
        org, admin, ann, bob = team["org"], team["admin"], team["ann"], team["bob"]
        await _meeting(session, bob, [ann], title="Bob's meeting", start_at=at(0), end_at=at(1))
        lesson, version = await _lesson(session, org, admin)
        await _assign(session, org, admin, ann, lesson, version)
        await service.create_event(
            session, user=ann, type="study_slot", lesson_id=lesson.id, start_at=at(2), end_at=at(3)
        )
        session.add(
            CalendarEvent(
                organization_id=org.id, owner_id=ann.id, type="external_google",
                title="Приём у врача", description="private", start_at=at(2.5), end_at=at(4),
                timezone="UTC", external_id="g1", external_calendar_id="primary",
            )
        )
        await session.flush()

        busy = await get_free_busy(
            session, caller=bob, user_ids=[ann.id, bob.id], start_at=at(-1), end_at=at(10)
        )
        assert busy[ann.id] == [(at(0), at(1)), (at(2), at(4))]  # slot + google merged
        assert busy[bob.id] == [(at(0), at(1))]

    async def test_declined_and_cancelled_and_all_day_do_not_block(self, session, team):
        ann, bob = team["ann"], team["bob"]
        declined = await _meeting(session, bob, [ann], start_at=at(0), end_at=at(1))
        await service.set_rsvp(session, user=ann, event_id=uuid.UUID(declined["id"]), status="declined")
        cancelled = await _meeting(session, ann, start_at=at(2), end_at=at(3))
        await service.cancel_event(session, user=ann, event_id=uuid.UUID(cancelled["id"]))
        holiday = CalendarEvent(
            organization_id=ann.organization_id, owner_id=ann.id, type="external_google",
            title="Holiday", timezone="UTC", external_id="g2", external_calendar_id="primary",
        )
        service.set_all_day(holiday, at(4).date())  # the whole day, overlapping at(4)..at(5)
        session.add(holiday)
        tentative = await _meeting(session, bob, [ann], start_at=at(6), end_at=at(7))
        await service.set_rsvp(session, user=ann, event_id=uuid.UUID(tentative["id"]), status="tentative")
        await session.flush()

        busy = await get_free_busy(session, caller=bob, user_ids=[ann.id], start_at=at(-1), end_at=at(10))
        assert busy[ann.id] == [(at(6), at(7))]

    async def test_other_tenants_users_are_not_found(self, session, team, other_organization):
        foreign = await _user(session, other_organization, "Foreign")
        with pytest.raises(NotFoundError):
            await get_free_busy(
                session, caller=team["ann"], user_ids=[team["bob"].id, foreign.id],
                start_at=at(0), end_at=at(1),
            )
        with pytest.raises(NotFoundError):
            await get_free_busy(
                session, caller=team["ann"], user_ids=[uuid.uuid4()], start_at=at(0), end_at=at(1),
            )

    async def test_limits(self, session, team):
        ann = team["ann"]
        with pytest.raises(ValidationError):
            await get_free_busy(session, caller=ann, user_ids=[ann.id], start_at=at(1), end_at=at(0))
        with pytest.raises(ValidationError):
            await get_free_busy(
                session, caller=ann, user_ids=[ann.id], start_at=at(0), end_at=at(0) + timedelta(days=90)
            )
        with pytest.raises(ValidationError):
            await get_free_busy(
                session, caller=ann, user_ids=[uuid.uuid4() for _ in range(51)], start_at=at(0), end_at=at(1)
            )


# ------------------------------------------------------------------- over HTTP


@pytest.fixture
async def world(migrated_db):
    factory = get_session_factory()
    async with factory() as s:
        orgs = []
        for label in ("a", "b"):
            org = Organization(name=f"Cal {label}", slug=f"cal-{label}-{uuid.uuid4().hex[:8]}", status="active")
            s.add(org)
            await s.flush()
            orgs.append(org)
        users = {}
        for key, org, role in (
            ("admin", orgs[0], "admin"), ("ann", orgs[0], "employee"),
            ("bob", orgs[0], "employee"), ("zed", orgs[1], "employee"),
        ):
            users[key] = User(
                organization_id=org.id, email=f"{key}-{uuid.uuid4().hex[:6]}@cal.local",
                first_name=key.title(), last_name="Test", status="active", role_code=role,
            )
        s.add_all(users.values())
        await s.commit()
        org_ids = [o.id for o in orgs]
    # Pooled connections belong to the loop that opened them; the HTTP client
    # runs its own, so start it from a clean pool (same as the offline tests).
    await dispose_engine()
    yield users
    await dispose_engine()
    async with get_session_factory()() as s:
        await s.execute(delete(Organization).where(Organization.id.in_(org_ids)))
        await s.commit()


@pytest.fixture
async def client(world):
    from main import create_app

    async with AsyncTestClient(app=create_app()) as c:
        yield c


def _auth(user):
    return {"Authorization": "Bearer " + create_access_token(
        user_id=user.id, organization_id=user.organization_id,
        role_code=user.role_code, email=user.email,
    )}


MEETING = {
    "type": "internal_meeting", "title": "Разбор урока по облачной архитектуре",
    "start_at": "2026-10-25T11:00:00Z", "end_at": "2026-10-25T11:30:00Z",
    "description": "Обсудим ошибки в тесте", "timezone": "Europe/Moscow",
}
WINDOW = {"start": "2026-10-25T00:00:00Z", "end": "2026-10-26T00:00:00Z"}


class TestHttp:
    async def test_every_endpoint_requires_a_token(self, client):
        eid = uuid.uuid4()
        calls = [
            client.get("/api/v1/calendar/events", params=WINDOW),
            client.post("/api/v1/calendar/events", json=MEETING),
            client.patch(f"/api/v1/calendar/events/{eid}", json={}),
            client.delete(f"/api/v1/calendar/events/{eid}"),
            client.post(f"/api/v1/calendar/events/{eid}/rsvp", json={"status": "accepted"}),
            client.post("/api/v1/calendar/free-busy", json={}),
            client.get("/api/v1/calendar/lessons"),
            client.get("/api/v1/calendar/people"),
        ]
        for call in calls:
            assert (await call).status_code == 401

    async def test_meeting_lifecycle_over_the_wire(self, client, world):
        ann, bob = _auth(world["ann"]), _auth(world["bob"])
        body = {**MEETING, "attendee_ids": [str(world["bob"].id)], "auto_create_google_meet": True}
        created = await client.post("/api/v1/calendar/events", json=body, headers=ann)
        assert created.status_code == 201, created.text
        event = created.json()
        assert event["organizer_id"] == str(world["ann"].id) and event["version"] == 1
        assert event["conference_status"] == "pending" and event["timezone"] == "Europe/Moscow"

        listed = await client.get("/api/v1/calendar/events", params=WINDOW, headers=bob)
        assert listed.status_code == 200
        (seen,) = [i for i in listed.json()["items"] if i["id"] == event["id"]]
        assert seen["my_rsvp"] == "needs_action"

        rsvp = await client.post(
            f"/api/v1/calendar/events/{event['id']}/rsvp", json={"status": "tentative"}, headers=bob
        )
        assert rsvp.status_code == 200 and rsvp.json()["my_rsvp"] == "tentative"
        bad = await client.post(
            f"/api/v1/calendar/events/{event['id']}/rsvp", json={"status": "maybe"}, headers=bob
        )
        assert bad.status_code == 400  # schema-level errors are 400 platform-wide

        patched = await client.patch(
            f"/api/v1/calendar/events/{event['id']}",
            json={"start_at": "2026-10-25T12:00:00Z", "expected_version": 1}, headers=ann,
        )
        assert patched.status_code == 200 and patched.json()["version"] == 2
        stale = await client.patch(
            f"/api/v1/calendar/events/{event['id']}",
            json={"title": "late", "expected_version": 1}, headers=ann,
        )
        assert stale.status_code == 409
        assert (
            await client.patch(f"/api/v1/calendar/events/{event['id']}", json={"title": "x"}, headers=bob)
        ).status_code == 403

        # null clears, absence keeps
        cleared = await client.patch(
            f"/api/v1/calendar/events/{event['id']}", json={"description": None}, headers=ann
        )
        assert cleared.json()["description"] is None and cleared.json()["title"] == MEETING["title"]

        assert (await client.delete(f"/api/v1/calendar/events/{event['id']}", headers=ann)).status_code == 204
        assert (await client.delete(f"/api/v1/calendar/events/{event['id']}", headers=ann)).status_code == 204
        after = await client.get("/api/v1/calendar/events", params=WINDOW, headers=bob)
        assert event["id"] not in [i["id"] for i in after.json()["items"]]

    async def test_other_companies_see_nothing_and_cannot_touch_anything(self, client, world):
        ann, zed = _auth(world["ann"]), _auth(world["zed"])
        event = (await client.post("/api/v1/calendar/events", json=MEETING, headers=ann)).json()
        base = f"/api/v1/calendar/events/{event['id']}"

        assert (await client.patch(base, json={"title": "x"}, headers=zed)).status_code == 404
        assert (await client.delete(base, headers=zed)).status_code == 404
        assert (await client.post(f"{base}/rsvp", json={"status": "accepted"}, headers=zed)).status_code == 404
        listed = await client.get("/api/v1/calendar/events", params=WINDOW, headers=zed)
        assert listed.json()["items"] == []
        # Inviting or probing a foreign user looks the same as an unknown id.
        invite = await client.post(
            "/api/v1/calendar/events",
            json={**MEETING, "attendee_ids": [str(world["zed"].id)]}, headers=ann,
        )
        assert invite.status_code == 404
        fb = await client.post(
            "/api/v1/calendar/free-busy",
            json={"user_ids": [str(world["zed"].id)], **{"start_at": WINDOW["start"], "end_at": WINDOW["end"]}},
            headers=ann,
        )
        assert fb.status_code == 404
        assert (await client.get("/api/v1/calendar/people", params={"q": "zed"}, headers=ann)).json()["items"] == []

    async def test_free_busy_exposes_intervals_and_nothing_else(self, client, world):
        ann, bob = _auth(world["ann"]), _auth(world["bob"])
        secret = "СЕКРЕТНОЕ-НАЗВАНИЕ"
        r = await client.post(
            "/api/v1/calendar/events",
            json={**MEETING, "title": secret, "description": secret,
                  "custom_meeting_url": "https://zoom.us/j/777"}, headers=ann,
        )
        assert r.status_code == 201

        fb = await client.post(
            "/api/v1/calendar/free-busy",
            json={"user_ids": [str(world["ann"].id)], "start_at": WINDOW["start"], "end_at": WINDOW["end"]},
            headers=bob,
        )
        assert fb.status_code == 200
        data = fb.json()
        assert data["users"] == [
            {"user_id": str(world["ann"].id),
             "busy": [{"start_at": "2026-10-25T11:00:00Z", "end_at": "2026-10-25T11:30:00Z"}]}
        ]
        assert secret not in fb.text and "zoom.us" not in fb.text

    async def test_validation_errors_use_the_unified_format(self, client, world):
        r = await client.post(
            "/api/v1/calendar/events", json={**MEETING, "end_at": MEETING["start_at"]},
            headers=_auth(world["ann"]),
        )
        assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
        naive = await client.post(
            "/api/v1/calendar/events", json={**MEETING, "start_at": "2026-10-25T11:00:00"},
            headers=_auth(world["ann"]),
        )
        assert naive.status_code == 400 and naive.json()["code"] == "VALIDATION_ERROR"  # no zone: ambiguous

    async def test_only_administrators_read_other_peoples_deadlines(self, client, world):
        q = {**WINDOW, "employee_id": str(world["ann"].id)}
        assert (await client.get("/api/v1/calendar/events", params=q, headers=_auth(world["admin"]))).status_code == 200
        assert (await client.get("/api/v1/calendar/events", params=q, headers=_auth(world["bob"]))).status_code == 403
