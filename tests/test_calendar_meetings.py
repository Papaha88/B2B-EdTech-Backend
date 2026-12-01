"""Corporate calendar: creating (task 06), changing and cancelling meetings (07), choosing
colleagues and departments (08), Free/Busy (09)."""

import asyncio
import json
import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import func, select, text

from app.config import get_settings
from app.db.models import AuditRecord, CalendarEvent, CalendarEventAttendee
from app.db.session import get_sessionmaker
from app.domains.calendar.freebusy import merge
from tests.conftest import Org, events, register
from tests.test_calendar import add_event, assign, at, invite, items, me

EVENTS = "/api/v1/calendar/events"
FREE_BUSY = "/api/v1/calendar/free-busy"
TITLE = "Разбор урока по облачной архитектуре"


class Team:
    def __init__(self, org: Org) -> None:
        self.org = org
        self.ids: dict[str, str] = {}
        self.h: dict[str, dict[str, str]] = {}
        self.depts: dict[str, str] = {}


PEOPLE = {
    # name: (first name, last name, department)
    "anna": ("Анна", "Иванова", None),
    "bob": ("Борис", "Петров", None),
    "carl": ("Карл", "Иванченко", "Sales"),
    "dora": ("Дора", "Смирнова", "Sales"),
    "emil": ("Эмиль", "Кузнецов", "EMEA"),
}


async def team(client: AsyncTestClient[Any]) -> Team:
    """Anna organizes; Sales has Carl and Dora, its sub-department EMEA has Emil."""
    org = await register(client, "Acme Corp")
    t = Team(org)
    sales = await org.department("Sales")
    emea = await org.department("EMEA", sales["id"])
    t.depts = {"Sales": sales["id"], "EMEA": emea["id"]}
    for name, (first, last, dept) in PEOPLE.items():
        extra: dict[str, Any] = {"first_name": first, "last_name": last}
        if dept:
            extra["department_id"] = t.depts[dept]
        user, headers = await org.employee(f"{name}@example.com", **extra)
        t.ids[name], t.h[name] = user["id"], headers
    t.ids["admin"], t.h["admin"] = await me(client, org.h), org.h
    return t


def meeting(**fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": TITLE,
        "type": "internal_meeting",
        "start_at": "2026-10-25T14:00:00+03:00",
        "end_at": "2026-10-25T14:30:00+03:00",
        "timezone": "Europe/Moscow",
    }
    body.update(fields)
    return body


async def error(resp: Any) -> tuple[int, str]:
    body = resp.json()
    codes = [e.get("code") for e in body.get("errors") or []]
    return resp.status_code, (codes[0] if codes else body.get("code", ""))


async def stored_events() -> int:
    async with get_sessionmaker()() as session:
        return await session.scalar(select(func.count()).select_from(CalendarEvent)) or 0


async def set_rsvp(event_id: str, user_id: str, status: str) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            text(
                "UPDATE calendar_event_attendees SET rsvp_status = :s, responded_at = now() "
                "WHERE event_id = :e AND user_id = :u"
            ),
            {"s": status, "e": uuid.UUID(event_id), "u": uuid.UUID(user_id)},
        )
        await session.commit()


def answers(event: dict[str, Any]) -> dict[str, str]:
    return {a["user_id"]: a["rsvp_status"] for a in event["attendees"]}


# --------------------------------------------------------------------------- 06: create


async def test_meeting_is_created_once_with_time_and_attendees(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    lesson_id, _ = await assign(t.org, t.ids["anna"])
    body = meeting(
        attendee_ids=[t.ids["bob"], t.ids["carl"], t.ids["bob"], t.ids["anna"]],  # a duplicate and herself
        department_id=t.depts["Sales"],
        linked_lesson_id=lesson_id,
        custom_meeting_url="https://telemost.example/j/123",
        description="  Обсудим ошибки в тесте  ",
        idempotency_key="form-1",
    )
    resp = await client.post(EVENTS, json=body, headers=t.h["anna"])
    assert resp.status_code == 201, resp.text
    event = resp.json()
    assert event["type"] == "internal_meeting" and event["visibility"] == "full" and event["version"] == 1
    assert (event["start_at"], event["end_at"], event["timezone"]) == (
        "2026-10-25T11:00:00Z",
        "2026-10-25T11:30:00Z",
        "Europe/Moscow",
    )
    assert event["title"] == TITLE and event["description"] == "Обсудим ошибки в тесте"
    assert event["meeting_url"] == "https://telemost.example/j/123"
    assert event["organizer"]["user_id"] == t.ids["anna"] and event["owner_id"] == t.ids["anna"]
    # Bob and Carl by id, Carl and Dora from Sales, Emil from its sub-department: everybody once, no organizer
    assert answers(event) == {t.ids[n]: "needs_action" for n in ("bob", "carl", "dora", "emil")}
    assert event["lesson"]["lesson_id"] == lesson_id
    assert event["permissions"] == {"can_edit": True, "can_cancel": True, "can_rsvp": False}

    # the same form sent again: the same meeting, nothing new
    again = await client.post(EVENTS, json=body, headers=t.h["anna"])
    assert again.status_code == 200 and again.json()["id"] == event["id"]
    assert await stored_events() == 1 and len(await events("calendar.event_created")) == 1

    # a double click: two requests at once
    double = meeting(idempotency_key="form-2", attendee_ids=[t.ids["bob"]])
    first, second = await asyncio.gather(
        client.post(EVENTS, json=double, headers=t.h["anna"]),
        client.post(EVENTS, json=double, headers=t.h["anna"]),
    )
    assert sorted([first.status_code, second.status_code]) == [200, 201]
    assert first.json()["id"] == second.json()["id"]
    assert await stored_events() == 2 and len(await events("calendar.event_created")) == 2
    # the key belongs to its author: Bob's "form-1" is another meeting
    bobs = await client.post(EVENTS, json=meeting(idempotency_key="form-1"), headers=t.h["bob"])
    assert bobs.status_code == 201 and bobs.json()["id"] != event["id"]

    # defaults: the zone of the server settings, nobody invited
    plain = await client.post(
        EVENTS,
        json={"title": "Фокус", "start_at": "2026-10-26T09:00:00Z", "end_at": "2026-10-26T10:00:00Z"},
        headers=t.h["anna"],
    )
    assert plain.status_code == 201
    assert plain.json()["timezone"] == "Europe/Moscow" and plain.json()["attendees"] == []

    # the invited see the meeting in their calendars; who is not invited does not
    day = (at(25), at(26))
    assert event["id"] in [e["id"] for e in await items(client, t.h["emil"], *day)]
    assert await items(client, t.h["admin"], *day) == []

    # the department is a snapshot: a newcomer of Sales is not added to the existing meeting
    await t.org.employee("fred@example.com", department_id=t.depts["Sales"])
    current = (await client.get(f"{EVENTS}/{event['id']}", headers=t.h["anna"])).json()
    assert len(current["attendees"]) == 4

    # what goes to the queue and the audit: ids, time and counters - never texts or links
    created = (await events("calendar.event_created"))[0]
    assert created.aggregate_id == uuid.UUID(event["id"]) and created.payload["version"] == 1
    assert sorted(created.payload["attendee_ids"]) == sorted(
        t.ids[n] for n in ("bob", "carl", "dora", "emil")
    )
    assert created.payload["organizer_id"] == t.ids["anna"]
    async with get_sessionmaker()() as session:
        audit = list(
            await session.scalars(select(AuditRecord).where(AuditRecord.action == "calendar.event_created"))
        )
    assert len(audit) == 4
    assert next(a for a in audit if a.target_id == event["id"]).meta["attendees"] == 4
    leaked = json.dumps(
        [e.payload for e in await events()] + [[a.changes, a.meta] for a in audit], ensure_ascii=False
    )
    for secret in (TITLE, "Обсудим", "telemost"):
        assert secret not in leaked


async def test_foreign_people_lessons_and_bad_intervals_are_rejected(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    other = await register(client, "Globex Inc")
    eve, _ = await other.employee("eve@example.com")
    pending = await t.org.invite("pending@example.com")
    r = await client.patch(f"/api/v1/employees/{pending['id']}", json={"status": "pending"}, headers=t.org.h)
    assert r.status_code == 200
    blocked, _ = await t.org.employee("blocked@example.com")
    r = await client.patch(f"/api/v1/employees/{blocked['id']}", json={"status": "blocked"}, headers=t.org.h)
    assert r.status_code == 200
    foreign_dept = await other.department("Sales")
    archived = await t.org.department("Old")
    async with get_sessionmaker()() as session:
        await session.execute(
            text("UPDATE departments SET status = 'archived' WHERE id = :id"),
            {"id": uuid.UUID(archived["id"])},
        )
        await session.commit()
    foreign_lesson = await other.published_lesson()
    unassigned = await t.org.published_lesson()
    draft = (await client.post("/api/v1/lessons", json={"title": "Draft"}, headers=t.org.h)).json()
    anna = t.h["anna"]

    async def rejected(**fields: Any) -> tuple[int, str]:
        return await error(await client.post(EVENTS, json=meeting(**fields), headers=anna))

    # people: another company, not activated, blocked, unknown - one bad id rejects the request
    for user_id in (eve["id"], pending["id"], blocked["id"], str(uuid.uuid4())):
        assert await rejected(attendee_ids=[t.ids["bob"], user_id]) == (422, "ATTENDEE_NOT_FOUND")
    for department_id in (foreign_dept["id"], archived["id"], str(uuid.uuid4())):
        assert await rejected(department_id=department_id) == (422, "DEPARTMENT_NOT_FOUND")
    # a lesson can be linked only by somebody who can open it
    for lesson_id in (foreign_lesson["id"], unassigned["id"], draft["id"], str(uuid.uuid4())):
        assert await rejected(linked_lesson_id=lesson_id) == (422, "LESSON_NOT_FOUND")
    assert (
        await client.post(EVENTS, json=meeting(linked_lesson_id=unassigned["id"]), headers=t.org.h)
    ).status_code == 201  # the admin can open it

    assert await rejected(end_at="2026-10-25T14:00:00+03:00") == (422, "INVALID_RANGE")
    assert await rejected(end_at="2026-10-25T13:00:00+03:00") == (422, "INVALID_RANGE")
    assert await rejected(start_at="2026-10-25T14:00:00") == (422, "TIMEZONE_REQUIRED")
    assert await rejected(end_at="2026-10-26T14:00:01+03:00") == (422, "DURATION_TOO_LONG")
    assert await rejected(start_at="1990-01-01T00:00:00Z", end_at="1990-01-01T01:00:00Z") == (
        422,
        "INVALID_RANGE",
    )
    assert await rejected(timezone="Mars/Olympus") == (422, "INVALID_TIMEZONE")
    assert await rejected(title="   ") == (422, "TITLE_REQUIRED")
    for url in (
        "javascript:alert(1)",
        "ftp://files.example/x",
        "https://",
        "telemost.example/j/1",
        "https://a b.c",
    ):
        assert await rejected(custom_meeting_url=url) == (422, "INVALID_MEETING_URL")
    assert await rejected(auto_create_google_meet=True, custom_meeting_url="https://zoom.example/1") == (
        422,
        "MEETING_URL_CONFLICT",
    )
    # nobody can have Google connected yet, so a Meet link cannot be promised
    assert await rejected(auto_create_google_meet=True) == (409, "GOOGLE_NOT_CONNECTED")
    assert (await client.post(EVENTS, json=meeting(type="lesson_deadline"), headers=anna)).status_code in (
        400,
        422,
    )
    assert (await client.post(EVENTS, json=meeting(title=""), headers=anna)).status_code in (400, 422)
    assert (await client.post(EVENTS, json=meeting())).status_code == 401

    monkey = pytest.MonkeyPatch()
    monkey.setattr(get_settings(), "calendar_max_attendees", 2)
    try:
        assert await rejected(department_id=t.depts["Sales"]) == (422, "TOO_MANY_ATTENDEES")
    finally:
        monkey.undo()
    assert await stored_events() == 1  # only the admin's meeting above


# --------------------------------------------------------------------------- 07: change and cancel


async def test_organizer_moves_changes_attendees_and_cancels(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    other = await register(client, "Globex Inc")
    anna, bob = t.h["anna"], t.h["bob"]
    created = await client.post(
        EVENTS, json=meeting(attendee_ids=[t.ids["bob"], t.ids["carl"]]), headers=anna
    )
    event_id = created.json()["id"]
    url = f"{EVENTS}/{event_id}"
    await set_rsvp(event_id, t.ids["bob"], "accepted")

    async def change(headers: dict[str, str], **fields: Any) -> Any:
        return await client.patch(url, json=fields, headers=headers)

    # an attendee sees the meeting but cannot move it for everybody; for the rest it does not exist
    assert await error(await change(bob, version=1, start_at="2026-10-25T15:00:00+03:00")) == (
        403,
        "FORBIDDEN",
    )
    for stranger in (t.h["dora"], t.h["admin"], other.h):
        assert (await change(stranger, version=1, title="Захват")).status_code == 404
        assert (await client.delete(url, headers=stranger)).status_code == 404
    assert (await client.delete(url, headers=bob)).status_code == 403
    assert (await client.get(url, headers=anna)).json()["version"] == 1

    # text only: a new version, answers stay
    r = await change(anna, version=1, title="Разбор урока", description=None)
    assert r.status_code == 200 and r.json()["version"] == 2 and r.json()["title"] == "Разбор урока"
    assert answers(r.json())[t.ids["bob"]] == "accepted"
    # the same again: nothing changes, nothing is announced
    r = await change(anna, version=2, title="Разбор урока")
    assert r.status_code == 200 and r.json()["version"] == 2
    assert len(await events("calendar.event_updated")) == 1

    # somebody edits an outdated copy
    stale = await change(anna, version=1, title="Старая вкладка")
    assert await error(stale) == (409, "VERSION_CONFLICT") and stale.json()["current_version"] == 2
    # two tabs save at once: one wins, the other is told to reload
    one, two = await asyncio.gather(
        change(anna, version=2, title="Вкладка 1"), change(anna, version=2, title="Вкладка 2")
    )
    assert sorted([one.status_code, two.status_code]) == [200, 409]
    winner = one if one.status_code == 200 else two
    assert winner.json()["version"] == 3

    # a move: answers were given for another time, so everybody is asked again
    r = await change(
        anna, version=3, start_at="2026-10-26T10:00:00+03:00", end_at="2026-10-26T11:00:00+03:00"
    )
    assert r.status_code == 200 and r.json()["version"] == 4
    assert (r.json()["start_at"], r.json()["end_at"]) == ("2026-10-26T07:00:00Z", "2026-10-26T08:00:00Z")
    assert answers(r.json()) == {t.ids["bob"]: "needs_action", t.ids["carl"]: "needs_action"}
    assert await items(client, bob, at(25), at(26)) == []
    assert [e["id"] for e in await items(client, bob, at(26), at(27))] == [event_id]
    # only the end is sent: the start stays
    r = await change(anna, version=4, end_at="2026-10-26T11:30:00+03:00")
    assert r.json()["start_at"] == "2026-10-26T07:00:00Z" and r.json()["end_at"] == "2026-10-26T08:30:00Z"
    assert await error(await change(anna, version=5, end_at="2026-10-26T09:00:00+03:00")) == (
        422,
        "INVALID_RANGE",
    )

    # attendees: the list is replaced, those who stay keep their answer
    await set_rsvp(event_id, t.ids["bob"], "tentative")
    r = await change(anna, version=5, attendee_ids=[t.ids["bob"], t.ids["dora"]])
    assert r.json()["version"] == 6
    assert answers(r.json()) == {t.ids["bob"]: "tentative", t.ids["dora"]: "needs_action"}
    assert await items(client, t.h["carl"], at(26), at(27)) == []  # Carl is out
    # a department is added to those already invited
    r = await change(anna, version=6, department_id=t.depts["EMEA"])
    assert set(answers(r.json())) == {t.ids["bob"], t.ids["dora"], t.ids["emil"]} and r.json()["version"] == 7
    assert await error(await change(anna, version=7, attendee_ids=[other.id])) == (422, "ATTENDEE_NOT_FOUND")
    assert (await client.get(url, headers=anna)).json()["version"] == 7

    updates = await events("calendar.event_updated")
    assert [e.payload["version"] for e in updates] == [2, 3, 4, 5, 6, 7]
    assert [e.payload["time_changed"] for e in updates] == [False, False, True, True, False, False]
    assert updates[4].payload["added_attendee_ids"] == [t.ids["dora"]]
    assert updates[4].payload["removed_attendee_ids"] == [t.ids["carl"]]
    assert updates[4].payload["changed"] == ["attendees"]
    assert "Вкладка" not in json.dumps([e.payload for e in updates], ensure_ascii=False)

    # cancel: once, however many times it is asked
    assert (await client.delete(url, headers=anna)).status_code == 204
    assert (await client.delete(url, headers=anna)).status_code == 204
    cancelled = await events("calendar.event_cancelled")
    assert len(cancelled) == 1 and cancelled[0].payload["version"] == 8
    assert sorted(cancelled[0].payload["attendee_ids"]) == sorted(t.ids[n] for n in ("bob", "dora", "emil"))
    assert await items(client, anna, at(26), at(27)) == [] and await items(client, bob, at(26), at(27)) == []
    shown = (await client.get(url, headers=bob)).json()
    assert shown["status"] == "cancelled" and shown["permissions"]["can_rsvp"] is False
    assert await error(await change(anna, version=8, title="Вернём")) == (409, "EVENT_CANCELLED")


async def test_system_and_google_events_cannot_be_changed_as_meetings(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    anna = t.h["anna"]
    lesson_id, assignment_id = await assign(t.org, t.ids["anna"])
    deadline = await add_event(
        t.org.id,
        t.ids["anna"],
        type="lesson_deadline",
        assignment_id=uuid.UUID(assignment_id),
        start_date=date(2026, 10, 25),
        end_date=date(2026, 10, 26),
        is_busy=False,
    )
    google = await add_event(t.org.id, t.ids["anna"], type="external_google")
    slot = await add_event(
        t.org.id,
        t.ids["anna"],
        type="study_slot",
        lesson_id=uuid.UUID(lesson_id),
        assignment_id=uuid.UUID(assignment_id),
    )
    for event_id in (deadline, google):
        r = await client.patch(f"{EVENTS}/{event_id}", json={"version": 1, "title": "Моё"}, headers=anna)
        assert await error(r) == (403, "EVENT_READ_ONLY")
        assert await error(await client.delete(f"{EVENTS}/{event_id}", headers=anna)) == (
            403,
            "EVENT_READ_ONLY",
        )
    # the admin sees the employee's deadline but cannot edit it either; her Google event does not exist for him
    r = await client.patch(f"{EVENTS}/{deadline}", json={"version": 1, "title": "Моё"}, headers=t.org.h)
    assert await error(r) == (403, "EVENT_READ_ONLY")
    assert (await client.delete(f"{EVENTS}/{google}", headers=t.org.h)).status_code == 404

    # a study slot is its owner's time: it can be moved and removed, and nothing else
    r = await client.patch(
        f"{EVENTS}/{slot}",
        json={"version": 1, "start_at": "2026-10-27T09:00:00Z", "end_at": "2026-10-27T09:30:00Z"},
        headers=anna,
    )
    assert (
        r.status_code == 200 and r.json()["start_at"] == "2026-10-27T09:00:00Z" and r.json()["version"] == 2
    )
    r = await client.patch(
        f"{EVENTS}/{slot}", json={"version": 2, "attendee_ids": [t.ids["bob"]]}, headers=anna
    )
    assert await error(r) == (422, "FIELD_NOT_ALLOWED")
    assert (await client.delete(f"{EVENTS}/{slot}", headers=t.h["bob"])).status_code == 404
    assert (await client.delete(f"{EVENTS}/{slot}", headers=anna)).status_code == 204
    async with get_sessionmaker()() as session:
        statuses = dict((await session.execute(select(CalendarEvent.id, CalendarEvent.status))).all())
    assert statuses[slot].value == "cancelled"
    assert statuses[deadline].value == statuses[google].value == "confirmed"


# --------------------------------------------------------------------------- 08: colleagues


async def test_colleague_search_stays_inside_the_company(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    other = await register(client, "Globex Inc")
    await other.employee("ivanov@example.org", first_name="Иван", last_name="Иванов")
    foreign_dept = await other.department("Sales")
    pending = await t.org.invite("pending@example.com", first_name="Пётр", last_name="Иванов")
    r = await client.patch(f"/api/v1/employees/{pending['id']}", json={"status": "pending"}, headers=t.org.h)
    assert r.status_code == 200
    blocked, _ = await t.org.employee("gone@example.com", first_name="Глеб", last_name="Иванов")
    await client.patch(f"/api/v1/employees/{blocked['id']}", json={"status": "blocked"}, headers=t.org.h)
    bob = t.h["bob"]

    async def found(headers: dict[str, str] = bob, **params: Any) -> list[str]:
        r = await client.get("/api/v1/calendar/colleagues", params=params, headers=headers)
        assert r.status_code == 200, r.text
        return [f"{c['first_name']} {c['last_name']}" for c in r.json()]

    # by surname, by a part of it, by email, by several words; sorted by surname
    assert await found(q="иван") == ["Анна Иванова", "Карл Иванченко"]
    assert await found(q="Иванова") == ["Анна Иванова"]
    assert await found(q="carl@example") == ["Карл Иванченко"]
    assert await found(q="иван карл") == ["Карл Иванченко"]
    assert await found(q="иванов", headers=t.h["anna"]) == []  # the caller is not offered to themself
    assert await found(q="%") == [] and await found(q="_") == []
    everyone = await found()
    assert "Борис Петров" not in everyone and len(everyone) == 5  # 4 colleagues and the admin
    assert await found(limit=2) == everyone[:2]

    r = await client.get("/api/v1/calendar/colleagues", params={"q": "карл"}, headers=bob)
    assert r.json() == [
        {
            "user_id": t.ids["carl"],
            "first_name": "Карл",
            "last_name": "Иванченко",
            "email": "carl@example.com",
            "department_id": t.depts["Sales"],
            "department_name": "Sales",
        }
    ]
    # a department with its sub-departments; another company's department is "not found"
    assert await found(department_id=t.depts["Sales"]) == [
        "Карл Иванченко",
        "Эмиль Кузнецов",
        "Дора Смирнова",
    ]
    assert await found(department_id=t.depts["EMEA"]) == ["Эмиль Кузнецов"]
    r = await client.get(
        "/api/v1/calendar/colleagues", params={"department_id": foreign_dept["id"]}, headers=bob
    )
    assert r.status_code == 404

    r = await client.get("/api/v1/calendar/departments", headers=bob)
    assert r.status_code == 200
    assert [(d["name"], d["path"], d["members"]) for d in r.json()] == [
        ("EMEA", "Sales/EMEA", 1),
        ("Sales", "Sales", 3),
    ]
    assert {d["department_id"] for d in r.json()} == set(t.depts.values())
    r = await client.get("/api/v1/calendar/departments", params={"q": "em"}, headers=bob)
    assert [d["name"] for d in r.json()] == ["EMEA"]
    assert (await client.get("/api/v1/calendar/colleagues")).status_code == 401


# --------------------------------------------------------------------------- 09: free/busy


def test_intervals_are_merged_and_cut_to_the_range() -> None:
    def t(hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 10, 26, hour, minute, tzinfo=UTC)

    raw = [
        (t(10), t(11)),
        (t(10, 30), t(11, 30)),
        (t(11, 30), t(12)),
        (t(14), t(15)),
        (t(7), t(8)),
        (t(16), t(18)),
    ]
    assert merge(raw, t(8), t(17)) == [(t(10), t(12)), (t(14), t(15)), (t(16), t(17))]
    assert merge(raw, t(10, 15), t(10, 45)) == [(t(10, 15), t(10, 45))]
    assert merge([], t(8), t(17)) == [] and merge([(t(9), t(10))], t(10), t(11)) == []


async def test_free_busy_shows_time_and_nothing_else(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    other = await register(client, "Globex Inc")
    eve, _ = await other.employee("eve@example.com")
    org_id, anna, bob = t.org.id, t.ids["anna"], t.ids["bob"]
    _, assignment_id = await assign(t.org, anna)
    aid = uuid.UUID(assignment_id)

    await add_event(
        org_id,
        anna,
        type="external_google",
        title="Приём у врача",
        description="Клиника на Ленина",
        meeting_url="https://meet.google.com/abc-private",
        external_event_id="google-secret-id",
        start_at=at(26, 8),
        end_at=at(26, 9),
    )
    await add_event(org_id, anna, title="Планёрка", start_at=at(26, 10), end_at=at(26, 11))
    await add_event(  # overlaps the meeting
        org_id, anna, type="study_slot", assignment_id=aid, start_at=at(26, 10, 30), end_at=at(26, 11, 30)
    )
    await add_event(org_id, anna, start_at=at(26, 11, 30), end_at=at(26, 12))  # touches the slot
    await add_event(org_id, anna, status="cancelled", start_at=at(26, 13), end_at=at(26, 14))
    await add_event(
        org_id, anna, type="external_google", is_busy=False, start_at=at(26, 15), end_at=at(26, 16)
    )
    await add_event(  # a deadline is a mark on the day, not occupied time
        org_id,
        anna,
        type="lesson_deadline",
        assignment_id=aid,
        start_date=date(2026, 10, 26),
        end_date=date(2026, 10, 27),
        is_busy=False,
    )
    await add_event(  # an all-day Google event marked as busy: the whole local day
        org_id,
        anna,
        type="external_google",
        title="Отпуск",
        start_date=date(2026, 10, 27),
        end_date=date(2026, 10, 28),
    )
    # Bob's meetings with Anna invited: declined is free, tentative and unanswered are busy
    for hour, answer in ((17, "declined"), (18, "tentative"), (19, "needs_action")):
        event_id = await add_event(org_id, bob, start_at=at(26, hour), end_at=at(26, hour + 1))
        await invite(org_id, event_id, anna, answer)

    async def ask(headers: dict[str, str], user_ids: list[str], start: str, end: str) -> Any:
        return await client.post(
            FREE_BUSY, json={"user_ids": user_ids, "start_at": start, "end_at": end}, headers=headers
        )

    resp = await ask(t.h["carl"], [anna, bob, anna], "2026-10-26T00:00:00Z", "2026-10-28T00:00:00Z")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"start_at", "end_at", "calendars"}
    assert [c["user_id"] for c in body["calendars"]] == [anna, bob]  # asked twice, answered once
    annas, bobs = body["calendars"]
    assert set(annas) == {"user_id", "busy", "external_calendar", "external_synced_at"}
    assert [(i["start_at"], i["end_at"]) for i in annas["busy"]] == [
        ("2026-10-26T08:00:00Z", "2026-10-26T09:00:00Z"),
        ("2026-10-26T10:00:00Z", "2026-10-26T12:00:00Z"),  # meeting + slot + touching meeting
        ("2026-10-26T18:00:00Z", "2026-10-26T20:00:00Z"),  # two invitations in a row
        ("2026-10-26T21:00:00Z", "2026-10-27T21:00:00Z"),  # the day off: Moscow midnight to midnight
    ]
    assert all(set(i) == {"start_at", "end_at"} for i in annas["busy"])
    assert [(i["start_at"], i["end_at"]) for i in bobs["busy"]] == [
        ("2026-10-26T17:00:00Z", "2026-10-26T20:00:00Z")
    ]
    # no Google data is "unknown", not "free"
    assert annas["external_calendar"] == "not_connected" and annas["external_synced_at"] is None
    for secret in ("врача", "Клиника", "meet.google", "google-secret-id", "Отпуск", "Планёрка"):
        assert secret not in resp.text

    # the day off starts at Moscow midnight; before it only the two invitations are glued together
    part = (await ask(t.h["carl"], [anna], "2026-10-26T12:00:00Z", "2026-10-26T21:00:00Z")).json()
    assert [(i["start_at"], i["end_at"]) for i in part["calendars"][0]["busy"]] == [
        ("2026-10-26T18:00:00Z", "2026-10-26T20:00:00Z")
    ]
    cut = (await ask(t.h["carl"], [anna], "2026-10-26T20:30:00Z", "2026-10-27T06:00:00Z")).json()
    assert [(i["start_at"], i["end_at"]) for i in cut["calendars"][0]["busy"]] == [
        ("2026-10-26T21:00:00Z", "2026-10-27T06:00:00Z")
    ]
    inside = (await ask(t.h["carl"], [anna], "2026-10-26T10:15:00+00:00", "2026-10-26T10:45:00+00:00")).json()
    assert [(i["start_at"], i["end_at"]) for i in inside["calendars"][0]["busy"]] == [
        ("2026-10-26T10:15:00Z", "2026-10-26T10:45:00Z")
    ]
    free = (await ask(t.h["carl"], [t.ids["dora"]], "2026-10-26T00:00:00Z", "2026-10-27T00:00:00Z")).json()
    assert free["calendars"][0]["busy"] == []
    # the admin gets exactly the same
    assert (await ask(t.org.h, [anna, bob], "2026-10-26T00:00:00Z", "2026-10-28T00:00:00Z")).json() == body

    # a foreign, blocked or unknown id rejects the whole request: no partial answer
    blocked, _ = await t.org.employee("gone@example.com")
    await client.patch(f"/api/v1/employees/{blocked['id']}", json={"status": "blocked"}, headers=t.org.h)
    for bad in (eve["id"], blocked["id"], str(uuid.uuid4())):
        r = await ask(t.h["carl"], [anna, bad], "2026-10-26T00:00:00Z", "2026-10-27T00:00:00Z")
        assert await error(r) == (422, "USER_NOT_FOUND") and "busy" not in r.text
    r = await ask(other.h, [anna], "2026-10-26T00:00:00Z", "2026-10-27T00:00:00Z")
    assert await error(r) == (422, "USER_NOT_FOUND")

    day = ("2026-10-26T00:00:00Z", "2026-10-27T00:00:00Z")
    assert await error(await ask(t.h["carl"], [anna], "2026-10-26T00:00:00", day[1])) == (
        422,
        "TIMEZONE_REQUIRED",
    )
    assert await error(await ask(t.h["carl"], [anna], day[1], day[0])) == (422, "INVALID_RANGE")
    assert await error(await ask(t.h["carl"], [anna], day[0], "2027-01-01T00:00:00Z")) == (
        422,
        "RANGE_TOO_LARGE",
    )
    assert (await ask(t.h["carl"], [], *day)).status_code in (400, 422)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(get_settings(), "calendar_free_busy_max_users", 1)
    try:
        assert await error(await ask(t.h["carl"], [anna, bob], *day)) == (422, "TOO_MANY_USERS")
    finally:
        monkey.undo()
    assert (
        await client.post(FREE_BUSY, json={"user_ids": [anna], "start_at": day[0], "end_at": day[1]})
    ).status_code == 401

    async with get_sessionmaker()() as session:  # reading availability leaves no trace in attendees
        assert await session.scalar(select(func.count()).select_from(CalendarEventAttendee)) == 3
