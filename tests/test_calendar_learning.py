"""Corporate calendar: automatic lesson deadlines (task 10), study slots and the lesson panel (11)."""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from litestar.testing import AsyncTestClient
from sqlalchemy import func, select, text

from app.config import get_settings
from app.db.models import Assignment, CalendarEvent
from app.db.session import get_sessionmaker
from app.domains.calendar import learning
from tests.conftest import Org, events, register
from tests.test_calendar import items, listing

EVENTS = "/api/v1/calendar/events"
PANEL = "/api/v1/calendar/lessons"
FREE_BUSY = "/api/v1/calendar/free-busy"


async def assign(org: Org, lesson: dict[str, Any], **body: Any) -> list[dict[str, Any]]:
    resp = await org.client.post(
        "/api/v1/assignments", json={"lesson_id": lesson["id"], **body}, headers=org.h
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def sql(statement: str, **params: Any) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(text(statement), params)
        await session.commit()


async def deadlines() -> list[CalendarEvent]:
    async with get_sessionmaker()() as session:
        return list(
            await session.scalars(
                select(CalendarEvent)
                .where(CalendarEvent.type == "lesson_deadline")
                .order_by(CalendarEvent.start_date, CalendarEvent.title)
            )
        )


async def reconcile() -> int:
    return await learning.reconcile_deadlines(get_sessionmaker(), get_settings())


def day(d: int, zone: str = "Europe/Moscow", month: int = 10) -> str:
    return datetime(2026, month, d, tzinfo=ZoneInfo(zone)).isoformat()


async def error(resp: Any) -> tuple[int, str]:
    body = resp.json()
    codes = [e.get("code") for e in body.get("errors") or []]
    return resp.status_code, (codes[0] if codes else body.get("code", ""))


# --------------------------------------------------------------------------- 10: deadlines


async def test_deadline_appears_on_the_right_day_for_every_client(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    evening = await org.published_lesson(title="Охрана труда", duration_seconds=1800)
    midnight = await org.published_lesson(title="Пожарная безопасность")
    optional = await org.published_lesson(title="Тайм-менеджмент")
    undated = await org.published_lesson(title="Без срока")
    who = {"employee_ids": [anna["id"]]}
    (first,) = await assign(org, evening, due_at="2026-10-25T18:00:00+03:00", is_required=True, **who)
    # due at midnight: the last day the lesson can still be done is the day before
    await assign(org, midnight, due_at="2026-10-26T00:00:00+03:00", is_required=True, **who)
    await assign(org, optional, due_at="2026-10-27T09:00:00+00:00", **who)  # not required, still shown
    await assign(org, undated, **who)

    stored = await deadlines()
    assert [(e.title, str(e.start_date), str(e.end_date)) for e in stored] == [
        ("Охрана труда", "2026-10-25", "2026-10-26"),
        ("Пожарная безопасность", "2026-10-25", "2026-10-26"),
        ("Тайм-менеджмент", "2026-10-27", "2026-10-28"),
    ]
    assert all(
        e.all_day and not e.is_busy and e.version == 1 and e.owner_id == uuid.UUID(anna["id"]) for e in stored
    )

    async def on_25() -> list[dict[str, Any]]:
        found = await items(client, ah, day(25), day(26), timezone="Europe/Moscow")
        return sorted(found, key=lambda e: e["title"])

    shown = await on_25()
    assert [e["title"] for e in shown] == ["Охрана труда", "Пожарная безопасность"]
    event = shown[0]
    assert event["type"] == "lesson_deadline" and event["all_day"] is True and event["source"] == "platform"
    assert (event["start_date"], event["end_date"]) == ("2026-10-25", "2026-10-26")
    assert event["lesson"] == {
        "lesson_id": evening["id"],
        "title": "Охрана труда",
        "duration_seconds": 1800,
        "assignment_id": first["id"],
        "assignment_status": "assigned",
        "is_required": True,
        "due_at": "2026-10-25T15:00:00Z",
        "player_url": f"/lessons/{evening['id']}",
    }
    assert event["permissions"] == {"can_edit": False, "can_cancel": False, "can_rsvp": False}

    # the same days whatever zone the client is in
    for zone in ("Asia/Vladivostok", "America/Los_Angeles", "UTC", "Europe/Moscow"):
        on_24 = await items(client, ah, day(24, zone), day(25, zone), timezone=zone)
        at_25 = await items(client, ah, day(25, zone), day(26, zone), timezone=zone)
        on_26 = await items(client, ah, day(26, zone), day(27, zone), timezone=zone)
        on_27 = await items(client, ah, day(27, zone), day(28, zone), timezone=zone)
        assert (len(on_24), len(at_25), len(on_26), len(on_27)) == (0, 2, 0, 1), zone
    week = await items(
        client, ah, day(19), day(26), timezone="Europe/Moscow"
    )  # a week grid ending on the 25th
    assert len(week) == 2

    # a finished or overdue lesson keeps its mark; the state comes from the assignment
    await sql("UPDATE assignments SET status = 'completed' WHERE id = :id", id=uuid.UUID(first["id"]))
    assert [e["lesson"]["assignment_status"] for e in await on_25()] == ["completed", "assigned"]
    assert await reconcile() == 0 and len(await deadlines()) == 3


async def test_assignment_changes_never_duplicate_or_orphan_deadlines(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    sales = await org.department("Sales")
    people = [await org.employee(f"user{i}@example.com", department_id=sales["id"]) for i in range(3)]
    anna, ah = people[0]
    lesson = await org.published_lesson(title="Охрана труда")
    created = await assign(org, lesson, department_ids=[sales["id"]], due_at="2026-10-25T18:00:00+03:00")
    assert len(created) == 3 and len(await deadlines()) == 3  # one each
    mine = next(a for a in created if a["employee_id"] == anna["id"])
    aid = uuid.UUID(mine["id"])

    # the same assignment sent again, the sync repeated, two workers at once: still one deadline each
    assert await assign(org, lesson, department_ids=[sales["id"]], due_at="2026-10-25T18:00:00+03:00") == []
    async with get_sessionmaker()() as session:
        rows = list(await session.scalars(select(Assignment)))
        await learning.sync_deadlines(session, rows, get_settings())
        await learning.sync_deadlines(session, rows, get_settings())
        await session.commit()
    assert await asyncio.gather(reconcile(), reconcile(), reconcile()) == [0, 0, 0]
    before = {e.assignment_id: e for e in await deadlines()}
    assert len(before) == 3 and all(e.version == 1 for e in before.values())

    # the due date moves: the same event moves with it
    await sql("UPDATE assignments SET due_at = '2026-11-03T12:00:00+03:00' WHERE id = :id", id=aid)
    assert await reconcile() == 1 and await reconcile() == 0
    after = {e.assignment_id: e for e in await deadlines()}
    assert len(after) == 3 and after[aid].id == before[aid].id
    assert str(after[aid].start_date) == "2026-11-03" and after[aid].version == 2
    assert after[aid].start_at == datetime(2026, 11, 2, 21, 0, tzinfo=UTC)
    assert await items(client, ah, day(25), day(26), timezone="Europe/Moscow") == []
    assert len(await items(client, ah, day(3, month=11), day(4, month=11), timezone="Europe/Moscow")) == 1

    # the lesson is renamed in the assigned version
    await sql(
        "UPDATE lesson_versions SET title = 'Охрана труда 2.0' WHERE id = :id",
        id=uuid.UUID(mine["lesson_version_id"]),
    )
    assert await reconcile() == 3
    assert {e.title for e in await deadlines()} == {"Охрана труда 2.0"}

    # events lost (or assignments made before the calendar existed): the worker brings them back
    await sql("DELETE FROM calendar_events WHERE type = 'lesson_deadline'")
    assert await asyncio.gather(reconcile(), reconcile()) in ([3, 0], [0, 3], [3, 3], [1, 2], [2, 1])
    assert len(await deadlines()) == 3

    # the due date is removed
    await sql("UPDATE assignments SET due_at = NULL WHERE id = :id", id=aid)
    assert await reconcile() == 1
    assert aid not in {e.assignment_id for e in await deadlines()} and len(await deadlines()) == 2

    # the assignment is revoked: its deadline leaves at once and does not come back
    other = next(a for a in created if a["employee_id"] == people[1][0]["id"])
    r = await client.post(f"/api/v1/assignments/{other['id']}/revoke", headers=org.h)
    assert r.status_code == 200, r.text
    left = await deadlines()
    assert [e.owner_id for e in left] == [uuid.UUID(people[2][0]["id"])]
    assert await reconcile() == 0 and len(await deadlines()) == 1
    assert await items(client, people[1][1], day(25), day(26), timezone="Europe/Moscow") == []

    # who sees an employee's deadline: the employee, the admin; a colleague does not
    third, third_h = people[2]
    span = (day(25), day(26))
    assert len(await items(client, third_h, *span, timezone="Europe/Moscow")) == 1
    assert len(await items(client, org.h, *span, timezone="Europe/Moscow", user_id=third["id"])) == 1
    assert await items(client, ah, *span, timezone="Europe/Moscow", user_id=third["id"]) == []
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(CalendarEvent)) == 1


# --------------------------------------------------------------------------- 11: study slots


async def test_study_slot_for_an_assigned_lesson(client: AsyncTestClient[Any]) -> None:
    org = await register(client)
    other = await register(client, "Globex Inc")
    anna, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")
    long_lesson = await org.published_lesson(title="Облачная архитектура", duration_seconds=2700)
    no_length = await org.published_lesson(title="Короткая памятка")
    unassigned = await org.published_lesson(title="Не моё")
    who = {"employee_ids": [anna["id"]]}
    (main,) = await assign(org, long_lesson, due_at="2030-03-20T18:00:00+03:00", is_required=True, **who)
    (memo,) = await assign(org, no_length, **who)
    (bobs,) = await assign(org, long_lesson, employee_ids=[bob["id"]])
    foreign = await other.published_lesson()
    # publishing estimates a length from the content; take it away to get a lesson without one
    for table, key in (("lessons", no_length["id"]), ("lesson_versions", memo["lesson_version_id"])):
        await sql(f"UPDATE {table} SET duration_seconds = NULL WHERE id = :id", id=uuid.UUID(key))

    # the panel: unfinished assigned lessons, nearest deadline first
    panel = (await client.get(PANEL, headers=ah)).json()
    assert panel == [
        {
            "assignment_id": main["id"],
            "lesson_id": long_lesson["id"],
            "title": "Облачная архитектура",
            "duration_seconds": 2700,
            "due_at": "2030-03-20T15:00:00Z",
            "deadline_date": "2030-03-20",
            "is_required": True,
            "status": "assigned",
            "player_url": f"/lessons/{long_lesson['id']}",
            "planned_slots": 0,
            "next_slot_at": None,
        },
        {
            "assignment_id": memo["id"],
            "lesson_id": no_length["id"],
            "title": "Короткая памятка",
            "duration_seconds": 1800,  # the lesson has no length: the platform default
            "due_at": None,
            "deadline_date": None,
            "is_required": False,
            "status": "assigned",
            "player_url": f"/lessons/{no_length['id']}",
            "planned_slots": 0,
            "next_slot_at": None,
        },
    ]

    async def plan(headers: dict[str, str] = ah, **fields: Any) -> Any:
        body = {"type": "study_slot", "start_at": "2030-03-18T10:00:00+03:00", **fields}
        return await client.post(EVENTS, json=body, headers=headers)

    # dropped on the grid: as long as the lesson, linked to the assignment, leads to the player
    r = await plan(lesson_id=long_lesson["id"], timezone="Europe/Moscow", idempotency_key="drag-1")
    assert r.status_code == 201, r.text
    slot = r.json()
    assert (
        slot["type"] == "study_slot" and slot["title"] == "Облачная архитектура" and slot["attendees"] is None
    )
    assert (slot["start_at"], slot["end_at"]) == ("2030-03-18T07:00:00Z", "2030-03-18T07:45:00Z")
    assert slot["lesson"]["assignment_id"] == main["id"] and slot["lesson"]["duration_seconds"] == 2700
    assert slot["lesson"]["player_url"] == f"/lessons/{long_lesson['id']}"
    assert slot["permissions"] == {"can_edit": True, "can_cancel": True, "can_rsvp": False}
    again = await plan(lesson_id=long_lesson["id"], timezone="Europe/Moscow", idempotency_key="drag-1")
    assert again.status_code == 200 and again.json()["id"] == slot["id"]

    # by assignment, with a length of the employee's own choice; a lesson without a length gets the default
    r = await plan(assignment_id=main["id"], start_at="2030-03-19T10:00:00Z", end_at="2030-03-19T10:20:00Z")
    assert r.status_code == 201 and r.json()["end_at"] == "2030-03-19T10:20:00Z"
    r = await plan(lesson_id=no_length["id"], start_at="2030-03-19T12:00:00Z")
    assert r.status_code == 201 and r.json()["end_at"] == "2030-03-19T12:30:00Z"
    assert r.json()["lesson"]["player_url"] == f"/lessons/{no_length['id']}"

    panel = (await client.get(PANEL, headers=ah)).json()
    assert [(p["planned_slots"], p["next_slot_at"]) for p in panel] == [
        (2, "2030-03-18T07:00:00Z"),
        (1, "2030-03-19T12:00:00Z"),
    ]
    created = [e for e in await events("calendar.event_created") if e.payload["type"] == "study_slot"]
    assert len(created) == 3 and created[0].payload["attendee_ids"] == []

    # only an own, unfinished assignment can be planned
    for fields in (
        {"lesson_id": unassigned["id"]},
        {"lesson_id": foreign["id"]},
        {"assignment_id": bobs["id"]},  # Bob's assignment of the same lesson
        {"lesson_id": str(uuid.uuid4())},
        {"lesson_id": no_length["id"], "assignment_id": main["id"]},  # do not match each other
    ):
        assert await error(await plan(**fields)) == (422, "LESSON_NOT_ASSIGNED"), fields
    assert await error(await plan()) == (422, "LESSON_REQUIRED")
    assert await error(await plan(headers=org.h, lesson_id=long_lesson["id"])) == (422, "LESSON_NOT_ASSIGNED")
    assert await error(await plan(lesson_id=long_lesson["id"], end_at="2030-03-18T09:00:00+03:00")) == (
        422,
        "INVALID_RANGE",
    )
    assert await error(await plan(lesson_id=long_lesson["id"], end_at="2030-03-20T10:00:00+03:00")) == (
        422,
        "DURATION_TOO_LONG",
    )
    assert await error(await plan(lesson_id=long_lesson["id"], start_at="2030-03-18T10:00:00")) == (
        422,
        "TIMEZONE_REQUIRED",
    )
    # the two event types do not mix
    for fields in (
        {"title": "Моё"},
        {"attendee_ids": [bob["id"]]},
        {"custom_meeting_url": "https://zoom.example/1"},
    ):
        assert await error(await plan(lesson_id=long_lesson["id"], **fields)) == (422, "FIELD_NOT_ALLOWED")
    meeting = {"title": "Встреча", "start_at": "2030-03-18T10:00:00Z", "end_at": "2030-03-18T11:00:00Z"}
    r = await client.post(EVENTS, json={**meeting, "lesson_id": long_lesson["id"]}, headers=ah)
    assert await error(r) == (422, "FIELD_NOT_ALLOWED")
    r = await client.post(
        EVENTS, json={"start_at": meeting["start_at"], "end_at": meeting["end_at"]}, headers=ah
    )
    assert await error(r) == (422, "TITLE_REQUIRED")
    r = await client.post(EVENTS, json={"title": "Встреча", "start_at": meeting["start_at"]}, headers=ah)
    assert await error(r) == (422, "END_REQUIRED")

    # for colleagues a slot is occupied time and nothing more
    seen = await items(client, bh, "2030-03-18T00:00:00Z", "2030-03-19T00:00:00Z", user_id=anna["id"])
    assert [(e["type"], e["title"], e["lesson"]) for e in seen] == [("busy", None, None)]
    r = await client.post(
        FREE_BUSY,
        json={"user_ids": [anna["id"]], "start_at": "2030-03-18T00:00:00Z", "end_at": "2030-03-19T00:00:00Z"},
        headers=bh,
    )
    assert r.json()["calendars"][0]["busy"] == [
        {"start_at": "2030-03-18T07:00:00Z", "end_at": "2030-03-18T07:45:00Z"}
    ]

    # moving and removing a slot is only re-planning: the due date and the progress stay as they were
    async def assignment_state() -> tuple[Any, ...]:
        async with get_sessionmaker()() as session:
            a = await session.get(Assignment, uuid.UUID(main["id"]))
            assert a is not None
            deadline = await session.scalar(
                select(CalendarEvent).where(
                    CalendarEvent.assignment_id == a.id, CalendarEvent.type == "lesson_deadline"
                )
            )
            assert deadline is not None
            return a.due_at, a.status, a.completed_at, deadline.start_date, deadline.version

    state = await assignment_state()
    r = await client.patch(
        f"{EVENTS}/{slot['id']}",
        json={"version": 1, "start_at": "2030-03-25T10:00:00+03:00", "end_at": "2030-03-25T10:45:00+03:00"},
        headers=ah,
    )
    assert (
        r.status_code == 200 and r.json()["start_at"] == "2030-03-25T07:00:00Z"
    )  # after the due date: allowed
    assert (await client.delete(f"{EVENTS}/{slot['id']}", headers=ah)).status_code == 204
    assert await assignment_state() == state
    assert (await client.get(PANEL, headers=ah)).json()[0]["planned_slots"] == 1

    # a finished lesson is not planned any more; a revoked one leaves the calendar with its slots
    await sql("UPDATE assignments SET status = 'completed' WHERE id = :id", id=uuid.UUID(memo["id"]))
    assert await error(await plan(lesson_id=no_length["id"])) == (422, "ASSIGNMENT_NOT_ACTIVE")
    r = await client.post(f"/api/v1/assignments/{main['id']}/revoke", headers=org.h)
    assert r.status_code == 200, r.text
    assert await error(await plan(lesson_id=long_lesson["id"])) == (422, "LESSON_NOT_ASSIGNED")
    assert (await client.get(PANEL, headers=ah)).json() == []
    assert (await listing(client, ah, "2030-03-01T00:00:00Z", "2030-04-01T00:00:00Z")).json()["items"][0][
        "title"
    ] == "Короткая памятка"  # the only event left: the slot of the other lesson
    cancelled = await events("calendar.event_cancelled")
    assert [e.payload.get("reason") for e in cancelled] == [None, "assignment_revoked"]
    async with get_sessionmaker()() as session:
        statuses = [
            s.value
            for s in await session.scalars(select(CalendarEvent.status).order_by(CalendarEvent.start_at))
        ]
    assert statuses == [
        "cancelled",
        "confirmed",
        "cancelled",
    ]  # 19 March 10:00 (revoked), 12:00 (memo), 25 March
