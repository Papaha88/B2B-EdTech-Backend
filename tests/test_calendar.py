"""Corporate calendar: storage (task 03), access rules and private projections (04), range read (05)."""

import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import delete, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.core.permissions import CurrentUser
from app.db.models import Assignment, CalendarEvent, CalendarEventAttendee, Lesson, User
from app.db.session import get_engine, get_sessionmaker
from app.domains.calendar import access, timeutil
from tests.conftest import Org, register

EVENTS = "/api/v1/calendar/events"
MSK = "Europe/Moscow"

SECRET_TITLE = "Приём у врача"
SECRET_DESCRIPTION = "Клиника на Ленина, кабинет 12"
SECRET_URL = "https://meet.google.com/abc-private"


def at(day: int, hour: int = 0, minute: int = 0, month: int = 10) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


async def me(client: AsyncTestClient[Any], headers: dict[str, str]) -> str:
    return (await client.get("/api/v1/me", headers=headers)).json()["id"]


async def add_event(org_id: str, owner_id: str, **fields: Any) -> uuid.UUID:
    """Store an event directly: creating events through the API belongs to later tasks."""
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organization_id": uuid.UUID(org_id),
        "owner_id": uuid.UUID(owner_id),
        "type": "internal_meeting",
        "status": "confirmed",
        "title": "Планёрка",
        "start_at": at(26, 10),
        "end_at": at(26, 11),
        "timezone": MSK,
        "all_day": False,
        "is_busy": True,
        "version": 1,
    }
    values.update(fields)
    if values["type"] == "external_google":
        values.setdefault("external_calendar_id", "primary")
        values.setdefault("external_event_id", uuid.uuid4().hex)
    if values.get("start_date") is not None:
        values["all_day"] = True
        values["start_at"], values["end_at"] = timeutil.all_day_bounds(
            values["start_date"], values["end_date"], ZoneInfo(values["timezone"])
        )
    async with get_sessionmaker()() as session:
        await session.execute(insert(CalendarEvent).values(**values))
        await session.commit()
    return values["id"]


async def invite(org_id: str, event_id: uuid.UUID, user_id: str, rsvp: str = "needs_action") -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            insert(CalendarEventAttendee).values(
                id=uuid.uuid4(),
                organization_id=uuid.UUID(org_id),
                event_id=event_id,
                user_id=uuid.UUID(user_id),
                rsvp_status=rsvp,
            )
        )
        await session.commit()


async def assign(org: Org, employee_id: str, due_at: str | None = None) -> tuple[str, str]:
    """A published lesson assigned to the employee: (lesson_id, assignment_id)."""
    lesson = await org.published_lesson(title="Охрана труда", duration_seconds=1800)
    body: dict[str, Any] = {"lesson_id": lesson["id"], "employee_ids": [employee_id]}
    if due_at:
        body["due_at"] = due_at
    resp = await org.client.post("/api/v1/assignments", json=body, headers=org.h)
    assert resp.status_code == 201, resp.text
    return lesson["id"], resp.json()[0]["id"]


async def listing(
    client: AsyncTestClient[Any],
    headers: dict[str, str],
    start: datetime | str,
    end: datetime | str,
    **params: Any,
) -> Any:
    query = {
        "start": start if isinstance(start, str) else start.isoformat(),
        "end": end if isinstance(end, str) else end.isoformat(),
        **params,
    }
    return await client.get(EVENTS, params=query, headers=headers)


async def items(
    client: AsyncTestClient[Any],
    headers: dict[str, str],
    start: datetime | str,
    end: datetime | str,
    **params: Any,
) -> list[dict[str, Any]]:
    resp = await listing(client, headers, start, end, **params)
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


# --------------------------------------------------------------------------- 03: storage


async def test_four_event_types_and_database_constraints(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    emp, _ = await org.employee("anna@example.com")
    lesson_id, assignment_id = await assign(org, emp["id"])
    oid, uid = org.id, emp["id"]

    meeting = await add_event(oid, uid, lesson_id=uuid.UUID(lesson_id), meeting_url="https://zoom.example/1")
    slot = await add_event(
        oid, uid, type="study_slot", lesson_id=uuid.UUID(lesson_id), assignment_id=uuid.UUID(assignment_id)
    )
    deadline = await add_event(
        oid,
        uid,
        type="lesson_deadline",
        assignment_id=uuid.UUID(assignment_id),
        start_date=date(2026, 10, 25),
        end_date=date(2026, 10, 26),
        is_busy=False,
    )
    google = await add_event(oid, uid, type="external_google", external_event_id="g-1", external_etag='"1"')
    await invite(oid, meeting, await me(client, org.h))

    async with get_sessionmaker()() as session:
        stored = {e.id: e for e in await session.scalars(select(CalendarEvent))}
    assert {e.type.value for e in stored.values()} == {
        "internal_meeting",
        "study_slot",
        "lesson_deadline",
        "external_google",
    }
    assert stored[meeting].start_at == at(26, 10) and stored[meeting].timezone == MSK
    assert stored[deadline].all_day and stored[deadline].start_date == date(2026, 10, 25)
    # local midnight in Moscow, kept as an instant in UTC
    assert stored[deadline].start_at == datetime(2026, 10, 24, 21, 0, tzinfo=UTC)
    assert stored[google].external_event_id == "g-1" and stored[slot].assignment_id is not None

    aid = uuid.UUID(assignment_id)
    broken: list[tuple[str, dict[str, Any]]] = [
        ("end_after_start", {"start_at": at(26, 11), "end_at": at(26, 11)}),
        ("end_after_start", {"start_at": at(26, 12), "end_at": at(26, 11)}),
        ("all_day_dates", {"all_day": True}),  # all-day without local dates
        (
            "external_mapping",
            {"type": "external_google", "external_event_id": None, "external_calendar_id": None},
        ),
        ("external_mapping", {"external_event_id": "g-2", "external_calendar_id": "primary"}),
        ("external_calendar", {"type": "external_google", "external_calendar_id": None}),
        ("lesson_types_have_assignment", {"type": "study_slot"}),
        ("deadline_is_all_day", {"type": "lesson_deadline", "assignment_id": aid}),
        ("uq_calendar_events_external", {"type": "external_google", "external_event_id": "g-1"}),
        (
            "uq_calendar_events_deadline_assignment",
            {
                "type": "lesson_deadline",
                "assignment_id": aid,
                "start_date": date(2026, 10, 27),
                "end_date": date(2026, 10, 28),
            },
        ),
    ]
    for constraint, fields in broken:
        with pytest.raises(IntegrityError, match=constraint):
            await add_event(oid, uid, **fields)
    for constraint, change in (
        ("all_day_dates", "start_date = '2026-10-26', end_date = '2026-10-26'"),  # dates in the wrong order
        ("calendar_event_type", "type = 'birthday'"),
        ("calendar_event_status", "status = 'postponed'"),
    ):
        with pytest.raises(IntegrityError, match=constraint):
            async with get_sessionmaker()() as session:
                await session.execute(
                    text(f"UPDATE calendar_events SET {change} WHERE id = :id"), {"id": deadline}
                )
    with pytest.raises(IntegrityError, match="uq_calendar_event_attendees_event_id_user_id"):
        await invite(oid, meeting, await me(client, org.h))

    # the lesson disappears: the meeting stays without its link, the slot and the deadline go with the assignment
    async with get_sessionmaker()() as session:
        await session.execute(delete(Lesson).where(Lesson.id == uuid.UUID(lesson_id)))
        await session.commit()
        left = {e.id: e for e in await session.scalars(select(CalendarEvent))}
        assert await session.scalar(select(Assignment.id).where(Assignment.id == aid)) is None
    assert set(left) == {meeting, google} and left[meeting].lesson_id is None


async def test_all_day_event_keeps_its_local_date_in_every_zone(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    emp, eh = await org.employee("anna@example.com")
    _, assignment_id = await assign(org, emp["id"])
    for zone_name in ("Asia/Vladivostok", "America/Los_Angeles"):
        async with get_sessionmaker()() as session:
            await session.execute(delete(CalendarEvent))
            await session.commit()
        await add_event(
            org.id,
            emp["id"],
            type="lesson_deadline",
            assignment_id=uuid.UUID(assignment_id),
            timezone=zone_name,
            start_date=date(2026, 10, 25),
            end_date=date(2026, 10, 26),
            is_busy=False,
            title="Дедлайн: Охрана труда",
        )
        # whatever zone the viewer is in, the deadline is on the 25th and only on the 25th
        for viewer_zone in ("Europe/Moscow", "Asia/Vladivostok", "America/Los_Angeles", "UTC"):
            tz = ZoneInfo(viewer_zone)

            def day(d: int, tz: ZoneInfo = tz) -> str:
                return datetime(2026, 10, d, tzinfo=tz).isoformat()

            on_25 = await items(client, eh, day(25), day(26), timezone=viewer_zone)
            assert [e["start_date"] for e in on_25] == ["2026-10-25"], (zone_name, viewer_zone)
            assert on_25[0]["end_date"] == "2026-10-26" and on_25[0]["all_day"] is True
            assert await items(client, eh, day(24), day(25), timezone=viewer_zone) == []
            assert await items(client, eh, day(26), day(27), timezone=viewer_zone) == []
    # without ?timezone the offsets of start/end themselves say which local dates are meant
    assert len(await items(client, eh, "2026-10-25T00:00:00+03:00", "2026-10-26T00:00:00+03:00")) == 1
    assert await items(client, eh, "2026-10-26T00:00:00+03:00", "2026-10-27T00:00:00+03:00") == []
    # the same instants written in UTC start on the 25th by the UTC calendar
    assert len(await items(client, eh, "2026-10-25T21:00:00Z", "2026-10-26T21:00:00Z")) == 1
    assert await items(client, eh, "2026-10-25T21:00:00Z", "2026-10-26T21:00:00Z", timezone=MSK) == []


# --------------------------------------------------------------------------- 04: access


class Company:
    """Alice owns one event of every type; Bob is invited to her meeting."""

    def __init__(self) -> None:
        self.ids: dict[str, str] = {}
        self.h: dict[str, dict[str, str]] = {}
        self.events: dict[str, uuid.UUID] = {}


async def company(client: AsyncTestClient[Any]) -> tuple[Org, Company]:
    org = await register(client, "Acme Corp")
    c = Company()
    sales = await org.department("Sales")
    hr = await org.department("HR")
    for name, dept in (("alice", sales), ("bob", None), ("carol", sales), ("dan", hr)):
        extra = {"department_id": dept["id"]} if dept else {}
        user, headers = await org.employee(f"{name}@example.com", **extra)
        c.ids[name], c.h[name] = user["id"], headers
    c.ids["admin"], c.h["admin"] = await me(client, org.h), org.h
    for manager, dept in (("carol", sales), ("dan", hr)):
        r = await client.post(
            f"/api/v1/employees/{c.ids[manager]}/roles",
            json={"role_code": "department_manager", "department_id": dept["id"], "permissions": []},
            headers=org.h,
        )
        assert r.status_code == 201, r.text
    lesson_id, assignment_id = await assign(org, c.ids["alice"])
    alice = c.ids["alice"]
    c.events["google"] = await add_event(
        org.id,
        alice,
        type="external_google",
        title=SECRET_TITLE,
        description=SECRET_DESCRIPTION,
        meeting_url=SECRET_URL,
        start_at=at(26, 8),
        end_at=at(26, 9),
    )
    c.events["meeting"] = await add_event(
        org.id,
        alice,
        title="Разбор урока",
        description="Обсудим ошибки в тесте",
        meeting_url="https://telemost.example/room",
        lesson_id=uuid.UUID(lesson_id),
        start_at=at(26, 10),
        end_at=at(26, 11),
    )
    await invite(org.id, c.events["meeting"], c.ids["bob"])
    c.events["slot"] = await add_event(
        org.id,
        alice,
        type="study_slot",
        title="Охрана труда",
        lesson_id=uuid.UUID(lesson_id),
        assignment_id=uuid.UUID(assignment_id),
        start_at=at(26, 13),
        end_at=at(26, 13, 30),
    )
    c.events["deadline"] = await add_event(
        org.id,
        alice,
        type="lesson_deadline",
        title="Дедлайн: Охрана труда",
        lesson_id=uuid.UUID(lesson_id),
        assignment_id=uuid.UUID(assignment_id),
        start_date=date(2026, 10, 26),
        end_date=date(2026, 10, 27),
        is_busy=False,
    )
    return org, c


DAY = (at(26), at(27))
PRIVATE_FIELDS = (
    "id",
    "title",
    "description",
    "meeting_url",
    "organizer",
    "attendees",
    "my_rsvp",
    "lesson",
    "source",
    "conference",
    "timezone",
    "version",
    "updated_at",
)


def assert_busy(event: dict[str, Any]) -> None:
    assert event["type"] == "busy" and event["visibility"] == "busy"
    assert all(event[name] is None for name in PRIVATE_FIELDS), event
    assert event["permissions"] == {"can_edit": False, "can_cancel": False, "can_rsvp": False}


async def test_owner_sees_everything_and_colleagues_only_busy(client: AsyncTestClient[Any]) -> None:
    org, c = await company(client)
    alice = c.ids["alice"]

    own = await items(client, c.h["alice"], *DAY)
    assert [e["type"] for e in own] == [
        "lesson_deadline",
        "external_google",
        "internal_meeting",
        "study_slot",
    ]
    by_type = {e["type"]: e for e in own}
    google = by_type["external_google"]
    assert (google["title"], google["description"], google["meeting_url"]) == (
        SECRET_TITLE,
        SECRET_DESCRIPTION,
        SECRET_URL,
    )
    assert google["source"] == "google" and google["permissions"]["can_edit"] is False
    meeting = by_type["internal_meeting"]
    assert meeting["organizer"]["user_id"] == alice and meeting["source"] == "platform"
    assert [(a["user_id"], a["rsvp_status"]) for a in meeting["attendees"]] == [
        (c.ids["bob"], "needs_action")
    ]
    assert meeting["permissions"] == {"can_edit": True, "can_cancel": True, "can_rsvp": False}
    assert meeting["lesson"]["title"] == "Охрана труда" and meeting["lesson"]["duration_seconds"] == 1800
    assert by_type["study_slot"]["lesson"]["assignment_id"] is not None
    assert by_type["lesson_deadline"]["permissions"]["can_edit"] is False  # system event

    # Bob is invited to the meeting: it is in his own calendar with full details and his own answer
    bobs = await items(client, c.h["bob"], *DAY)
    assert [e["type"] for e in bobs] == ["internal_meeting"]
    assert bobs[0]["my_rsvp"] == "needs_action" and bobs[0]["lesson"]["assignment_id"] is None
    assert bobs[0]["permissions"] == {"can_edit": False, "can_cancel": False, "can_rsvp": True}

    # ... and Alice's calendar shows him the rest as nameless intervals; her deadline is not his business
    resp = await listing(client, c.h["bob"], *DAY, user_id=alice)
    seen = resp.json()["items"]
    assert resp.json()["owner_id"] == alice
    assert [e["type"] for e in seen] == ["busy", "internal_meeting", "busy"]
    assert_busy(seen[0])
    assert_busy(seen[2])
    assert (seen[0]["start_at"], seen[0]["end_at"]) == ("2026-10-26T08:00:00Z", "2026-10-26T09:00:00Z")
    for secret in (
        SECRET_TITLE,
        SECRET_DESCRIPTION,
        SECRET_URL,
        str(c.events["google"]),
        str(c.events["slot"]),
    ):
        assert secret not in resp.text

    # the admin is no exception for Google events, and by default not for other people's meetings either
    resp = await listing(client, c.h["admin"], *DAY, user_id=alice)
    seen = resp.json()["items"]
    assert [e["type"] for e in seen] == ["lesson_deadline", "busy", "busy", "busy"]
    assert seen[0]["title"] == "Дедлайн: Охрана труда" and seen[0]["lesson"]["assignment_id"] is None
    for secret in (SECRET_TITLE, SECRET_DESCRIPTION, SECRET_URL, "Разбор урока", "telemost"):
        assert secret not in resp.text
    assert await items(client, c.h["admin"], *DAY) == []  # nothing of this is in the admin's own calendar

    # deadlines of an employee: the manager of her department sees them, another department's manager does not
    assert [e["type"] for e in await items(client, c.h["carol"], *DAY, user_id=alice)] == [
        "lesson_deadline",
        "busy",
        "busy",
        "busy",
    ]
    assert [e["type"] for e in await items(client, c.h["dan"], *DAY, user_id=alice)] == [
        "busy",
        "busy",
        "busy",
    ]

    # cancelled events and events that do not occupy time are not "busy"
    await add_event(org.id, alice, status="cancelled", start_at=at(26, 15), end_at=at(26, 16))
    await add_event(
        org.id, alice, type="external_google", is_busy=False, start_at=at(26, 17), end_at=at(26, 18)
    )
    assert len(await items(client, c.h["bob"], *DAY, user_id=alice)) == 3
    assert len(await items(client, c.h["alice"], *DAY)) == 5  # her own "free" Google event is hers to see


async def test_foreign_ids_do_not_widen_access(client: AsyncTestClient[Any]) -> None:
    org, c = await company(client)
    other = await register(client, "Globex Inc")
    eve, eve_h = await other.employee("eve@example.com")

    # another company: neither the calendar of a user nor a single event exists
    for headers in (other.h, eve_h):
        resp = await listing(client, headers, *DAY, user_id=c.ids["alice"])
        assert resp.status_code == 404 and SECRET_TITLE not in resp.text
        for event_id in c.events.values():
            assert (await client.get(f"{EVENTS}/{event_id}", headers=headers)).status_code == 404
    assert (await listing(client, c.h["bob"], *DAY, user_id=eve["id"])).status_code == 404
    assert (await listing(client, c.h["bob"], *DAY, user_id=str(uuid.uuid4()))).status_code == 404

    def status(name: str, event: str) -> Any:
        return client.get(f"{EVENTS}/{c.events[event]}", headers=c.h[name])

    # a single event is readable only in full: by its owner, the invited, and for deadlines by who may see them
    for event in ("google", "meeting", "slot", "deadline"):
        assert (await status("alice", event)).status_code == 200
    assert (await status("bob", "meeting")).json()["my_rsvp"] == "needs_action"
    for name, event in (
        ("bob", "google"),
        ("bob", "slot"),
        ("bob", "deadline"),
        ("admin", "google"),
        ("admin", "slot"),
        ("admin", "meeting"),
        ("carol", "meeting"),
        ("dan", "deadline"),
    ):
        resp = await status(name, event)
        assert resp.status_code == 404, (name, event)
        assert SECRET_TITLE not in resp.text
    assert (await status("admin", "deadline")).status_code == 200
    assert (await status("carol", "deadline")).status_code == 200

    # a row whose company does not match the attendee's company gives nothing either
    await invite(other.id, c.events["meeting"], eve["id"])
    assert (await client.get(f"{EVENTS}/{c.events['meeting']}", headers=eve_h)).status_code == 404
    assert await items(client, eve_h, *DAY) == []

    # a blocked colleague has no calendar to look at
    r = await client.patch(f"/api/v1/employees/{c.ids['alice']}", json={"status": "blocked"}, headers=org.h)
    assert r.status_code == 200, r.text
    assert (await listing(client, c.h["bob"], *DAY, user_id=c.ids["alice"])).status_code == 404
    assert (await listing(client, c.h["alice"], *DAY)).status_code == 401
    assert (
        await client.get(EVENTS, params={"start": at(26).isoformat(), "end": at(27).isoformat()})
    ).status_code == 401


def test_policy_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Who may edit, cancel and answer: pure rules, used by the write endpoints of later tasks."""
    settings = get_settings()
    org_id, other_org = uuid.uuid4(), uuid.uuid4()

    def person(role: str = "employee", org: uuid.UUID = org_id) -> CurrentUser:
        return CurrentUser(
            id=uuid.uuid4(),
            organization_id=org,
            email="x@example.com",
            first_name="X",
            last_name="Y",
            role_code=role,
            department_id=None,
        )

    owner, guest, admin, stranger, outsider = (
        person(),
        person(),
        person("admin"),
        person(),
        person(org=other_org),
    )

    def event(kind: str, status: str = "confirmed") -> CalendarEvent:
        return CalendarEvent(
            id=uuid.uuid4(), organization_id=org_id, owner_id=owner.id, type=kind, status=status, is_busy=True
        )

    def rights(user: CurrentUser, e: CalendarEvent, attendee: bool = False) -> tuple[bool, bool, bool]:
        return (
            access.can_edit(user, e, settings),
            access.can_cancel(user, e, settings),
            access.can_rsvp(user, e, is_attendee=attendee),
        )

    meeting = event("internal_meeting")
    assert rights(owner, meeting) == (True, True, False)
    assert rights(guest, meeting, attendee=True) == (False, False, True)
    assert rights(stranger, meeting) == (False, False, False)
    assert rights(admin, meeting) == (False, False, False)
    assert rights(outsider, meeting, attendee=True) == (False, False, False)
    assert rights(owner, event("internal_meeting", "cancelled")) == (False, False, False)
    assert rights(guest, event("internal_meeting", "cancelled"), attendee=True) == (False, False, False)
    assert rights(owner, event("study_slot")) == (True, True, False)
    assert rights(admin, event("study_slot")) == (False, False, False)
    for kind in ("lesson_deadline", "external_google"):  # system and Google events are read-only here
        assert rights(owner, event(kind)) == (False, False, False)
        assert rights(admin, event(kind)) == (False, False, False)

    def seen(user: CurrentUser, e: CalendarEvent, *, attendee: bool = False, reads: bool = False) -> str:
        viewer = access.Viewer(user=user, reads_owner_assignments=reads)
        return access.visibility(viewer, e, is_attendee=attendee, settings=settings).value

    assert seen(admin, meeting) == "busy" and seen(admin, event("external_google")) == "busy"
    assert seen(outsider, meeting, attendee=True) == "hidden"
    assert seen(stranger, event("lesson_deadline")) == "hidden"
    assert seen(stranger, event("lesson_deadline"), reads=True) == "full"

    # the switch for the open product question: the admin manages meetings, and still nothing else
    monkeypatch.setattr(settings, "calendar_admin_manages_meetings", True)
    assert rights(admin, meeting) == (True, True, False) and seen(admin, meeting) == "full"
    assert rights(admin, event("study_slot")) == (False, False, False)
    assert seen(admin, event("external_google")) == "busy" and seen(admin, event("study_slot")) == "busy"
    assert rights(person("admin", other_org), meeting) == (False, False, False)


# --------------------------------------------------------------------------- 05: range read

EVENT_FIELDS = {
    "id",
    "type",
    "visibility",
    "owner_id",
    "status",
    "start_at",
    "end_at",
    "timezone",
    "all_day",
    "start_date",
    "end_date",
    "title",
    "description",
    "meeting_url",
    "organizer",
    "attendees",
    "my_rsvp",
    "lesson",
    "source",
    "conference",
    "permissions",
    "version",
    "updated_at",
}


async def test_range_borders_validation_and_contract(
    client: AsyncTestClient[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    emp, eh = await org.employee("anna@example.com")
    uid = emp["id"]

    # nothing stored: an empty list, not an error
    resp = await listing(client, eh, at(26), at(27))
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == [] and body["truncated"] is False and body["owner_id"] == uid
    assert body["sync"] == {
        "google": {
            "connected": False,
            "status": "not_connected",
            "last_synced_at": None,
            "window_start": None,
            "window_end": None,
        }
    }
    assert set(body) == {"owner_id", "start", "end", "items", "truncated", "sync"}

    event_id = await add_event(org.id, uid, start_at=at(26, 10), end_at=at(26, 11))
    await add_event(org.id, uid, title="Ночная", start_at=at(25, 22), end_at=at(26, 2))
    await add_event(org.id, uid, title="Отменена", status="cancelled", start_at=at(26, 10), end_at=at(26, 11))

    async def titles(start: datetime, end: datetime) -> list[str]:
        return [e["title"] for e in await items(client, eh, start, end)]

    assert await titles(at(26, 9), at(26, 10)) == []  # ends where the event begins
    assert await titles(at(26, 11), at(26, 12)) == []  # begins where the event ends
    assert await titles(at(26, 9), at(26, 10, 1)) == ["Планёрка"]
    assert await titles(at(26, 10, 59), at(26, 12)) == ["Планёрка"]
    assert await titles(at(26, 10, 15), at(26, 10, 45)) == ["Планёрка"]  # range inside the event
    assert await titles(at(26), at(27)) == ["Ночная", "Планёрка"]  # crosses midnight; sorted by start
    assert await titles(at(25), at(26)) == ["Ночная"]
    assert await titles(at(27), at(28)) == []

    item = (await items(client, eh, at(26, 9), at(26, 12)))[0]
    assert set(item) == EVENT_FIELDS
    assert item["id"] == str(event_id) and item["version"] == 1
    assert (item["start_at"], item["end_at"], item["timezone"]) == (
        "2026-10-26T10:00:00Z",
        "2026-10-26T11:00:00Z",
        MSK,
    )
    assert item["all_day"] is False and item["start_date"] is None and item["attendees"] == []
    assert (await client.get(f"{EVENTS}/{event_id}", headers=eh)).json() == item

    async def error(start: str, end: str, **params: Any) -> tuple[int, str]:
        r = await listing(client, eh, start, end, **params)
        errors = r.json().get("errors") or [{}]
        return r.status_code, errors[0].get("code", "")

    assert await error("2026-10-26T00:00:00", "2026-10-27T00:00:00Z") == (422, "TIMEZONE_REQUIRED")
    assert await error("2026-10-26T00:00:00Z", "2026-10-27T00:00:00") == (422, "TIMEZONE_REQUIRED")
    assert await error("2026-10-27T00:00:00Z", "2026-10-27T00:00:00Z") == (422, "INVALID_RANGE")
    assert await error("2026-10-27T00:00:00Z", "2026-10-26T00:00:00Z") == (422, "INVALID_RANGE")
    assert await error("2026-10-01T00:00:00Z", "2026-12-02T00:00:01Z") == (422, "RANGE_TOO_LARGE")
    assert (await listing(client, eh, "2026-10-01T00:00:00Z", "2026-12-02T00:00:00Z")).status_code == 200
    for bad_zone in ("Moscow/Europe", "+03:00", "../../etc/passwd"):
        assert await error("2026-10-26T00:00:00Z", "2026-10-27T00:00:00Z", timezone=bad_zone) == (
            422,
            "INVALID_TIMEZONE",
        )
    assert (await client.get(EVENTS, params={"start": "2026-10-26T00:00:00Z"}, headers=eh)).status_code in (
        400,
        422,
    )
    assert (await listing(client, eh, "вчера", "2026-10-27T00:00:00Z")).status_code in (400, 422)

    # more events than one response may carry: the first ones and an explicit flag
    monkeypatch.setattr(get_settings(), "calendar_max_events_per_request", 1)
    capped = (await listing(client, eh, at(26), at(27))).json()
    assert [e["title"] for e in capped["items"]] == ["Ночная"] and capped["truncated"] is True

    schema = (await client.get("/api/v1/schema/openapi.json")).json()
    operation = schema["paths"]["/api/v1/calendar/events"]["get"]
    assert {p["name"] for p in operation["parameters"]} == {"start", "end", "timezone", "user_id"}
    assert {p["name"] for p in operation["parameters"] if p["required"]} == {"start", "end"}
    assert set(schema["components"]["schemas"]["CalendarEventOut"]["properties"]) == EVENT_FIELDS
    assert "/api/v1/calendar/events/{event_id}" in schema["paths"]


async def test_month_of_a_busy_calendar_is_read_within_a_second(client: AsyncTestClient[Any]) -> None:
    """Agreed load is not defined yet; this set is ours: 3 000 own events over a year, 300 of them
    meetings with 5 attendees each, among 30 000 events of 60 colleagues."""
    org = await register(client)
    emp, eh = await org.employee("anna@example.com")
    org_id, uid = uuid.UUID(org.id), uuid.UUID(emp["id"])
    # colleagues are stored directly: the free plan of a fresh company stops at 10 employees
    people = [{"id": str(uuid.uuid4())} for _ in range(60)]
    async with get_sessionmaker()() as session:
        await session.execute(
            insert(User),
            [
                {
                    "id": uuid.UUID(p["id"]),
                    "organization_id": org_id,
                    "email": f"user{i}@example.com",
                    "first_name": "Коллега",
                    "last_name": f"№{i}",
                    "status": "active",
                    "role_code": "employee",
                }
                for i, p in enumerate(people)
            ],
        )
        await session.commit()
    year_start = datetime(2026, 1, 1, tzinfo=UTC)

    def row(owner: uuid.UUID, n: int, kind: str = "internal_meeting") -> dict[str, Any]:
        start = year_start + timedelta(minutes=175 * n)
        return {
            "id": uuid.uuid4(),
            "organization_id": org_id,
            "owner_id": owner,
            "type": kind,
            "status": "confirmed",
            "title": f"Событие {n}",
            "start_at": start,
            "end_at": start + timedelta(minutes=45),
            "timezone": MSK,
            "all_day": False,
            "is_busy": True,
            "version": 1,
            "external_calendar_id": "primary" if kind == "external_google" else None,
            "external_event_id": uuid.uuid4().hex if kind == "external_google" else None,
        }

    own = [row(uid, n, "external_google" if n % 3 == 0 else "internal_meeting") for n in range(3000)]
    others = [row(uuid.UUID(p["id"]), n * 6) for p in people for n in range(500)]
    meetings = [e for e in own if e["type"] == "internal_meeting"][:300]
    attendees = [
        {
            "id": uuid.uuid4(),
            "organization_id": org_id,
            "event_id": e["id"],
            "user_id": uuid.UUID(people[(i + k) % 60]["id"]),
            "rsvp_status": "accepted",
        }
        for i, e in enumerate(meetings)
        for k in range(5)
    ]
    # the user is also invited to 600 meetings of colleagues, about 60 a month
    invited = [
        {
            "id": uuid.uuid4(),
            "organization_id": org_id,
            "event_id": e["id"],
            "user_id": uid,
            "rsvp_status": "needs_action",
        }
        for e in others[::50]
    ]
    async with get_sessionmaker()() as session:
        for chunk_start in range(0, len(own + others), 2000):
            await session.execute(insert(CalendarEvent), (own + others)[chunk_start : chunk_start + 2000])
        await session.execute(insert(CalendarEventAttendee), attendees + invited)
        await session.execute(text("ANALYZE calendar_events"))
        await session.execute(text("ANALYZE calendar_event_attendees"))
        await session.commit()

    await listing(client, eh, at(1, month=3), at(2, month=3))  # warm-up: connection and statement cache
    timings = []
    for month in (2, 6, 11):
        started = time.perf_counter()
        resp = await listing(client, eh, at(1, month=month), at(1, month=month + 1), timezone=MSK)
        timings.append(time.perf_counter() - started)
        assert resp.status_code == 200
        body = resp.json()
        # about 240 own events a month, plus 60 invitations in the months that have them
        assert 230 <= len(body["items"]) <= 340 and body["truncated"] is False
        assert all(e["visibility"] == "full" for e in body["items"])
    print(f"\ncalendar month read: {', '.join(f'{t * 1000:.0f} ms' for t in timings)}")
    assert max(timings) < 1.0, timings


@pytest.fixture
async def migration_database_url() -> AsyncIterator[str]:
    database = f"edtech_migrations_{uuid.uuid4().hex}"
    url = make_url(get_settings().database_url).set(database=database)
    async with get_engine().connect() as connection:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await connection.exec_driver_sql(f'CREATE DATABASE "{database}"')
        try:
            yield url.render_as_string(hide_password=False)
        finally:
            await connection.exec_driver_sql(f'DROP DATABASE "{database}"')


def test_migration_applies_and_rolls_back(migration_database_url: str) -> None:
    env = {**os.environ, "DATABASE_URL": migration_database_url}

    def alembic(*args: str) -> None:
        subprocess.run([sys.executable, "-m", "alembic", *args], check=True, env=env)

    # Check calendar rollback before applying the irreversible registration repair in 0021.
    alembic("upgrade", "0016")
    alembic("downgrade", "0008")
    alembic("upgrade", "head")
    alembic("downgrade", "0021")
    alembic("upgrade", "head")
