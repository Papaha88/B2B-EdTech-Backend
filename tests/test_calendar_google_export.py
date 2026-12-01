"""Corporate calendar: writing meetings and study slots to the participants' Google calendars (task 17).

The fake keeps one calendar per Google account (an access token belongs to an account), accepts
inserts with a client-chosen id, keeps deleted ids like Google does (a second insert gets 409, an
update brings the event back) and records every write.
"""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import select, text, update

from app.config import get_settings
from app.db.models import CalendarEvent, CalendarGoogleExport, EmailTask, Lesson
from app.db.session import get_sessionmaker
from app.domains.calendar import google, google_export, google_sync
from app.domains.notifications.email import build_message
from tests.test_calendar import assign
from tests.test_calendar_google import BASE, FakeGoogle, connect
from tests.test_calendar_meetings import EVENTS, meeting, team

API_PATH = "/calendar/v3/calendars/primary/events"
MSK = ZoneInfo("Europe/Moscow")
START = (datetime.now(UTC) + timedelta(days=2)).replace(hour=8, minute=0, second=0, microsecond=0)


class GoogleCalendars(FakeGoogle):
    def __init__(self) -> None:
        super().__init__()
        self.owner_of_token: dict[str, str] = {}
        self.calendars: dict[str, dict[str, dict[str, Any]]] = {}
        self.deleted: dict[str, set[str]] = {}
        self.writes: list[tuple[str, str, str]] = []  # (sub, method, id)
        self.fail_next: list[httpx.Response] = []
        self.store_then_fail = False
        self.seq = 0

    def _tokens(self, sub: str, email: str, scope: str, aud: str, *, with_refresh: bool) -> dict[str, Any]:
        body = super()._tokens(sub, email, scope, aud, with_refresh=with_refresh)
        self.owner_of_token[body["access_token"]] = sub
        return body

    def calendar(self, sub: str) -> dict[str, dict[str, Any]]:
        return self.calendars.setdefault(sub, {})

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "www.googleapis.com":
            return await super().handler(request)
        sub = self.owner_of_token.get(request.headers.get("Authorization", "").removeprefix("Bearer "))
        if sub is None:
            return httpx.Response(401, json={"error": {"code": 401}})
        cal, gone = self.calendar(sub), self.deleted.setdefault(sub, set())
        params = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        event_id = request.url.path.removeprefix(API_PATH).strip("/")
        if request.method == "GET":  # events.list for the import: the whole calendar, one page
            self.seq += 1
            return httpx.Response(
                200,
                json={
                    "timeZone": "Europe/Moscow",
                    "items": list(cal.values()),
                    "nextSyncToken": f"sync-{self.seq}",
                },
            )
        assert params.get("sendUpdates") == "none", params  # Google must not mail anybody
        if self.fail_next:
            return self.fail_next.pop(0)
        body = json.loads(request.content) if request.content else {}
        assert "attendees" not in body  # a private copy, not an invitation
        self.writes.append((sub, request.method, event_id or body.get("id", "")))
        if request.method == "POST":
            if body["id"] in cal or body["id"] in gone:
                return httpx.Response(409, json={"error": {"code": 409, "errors": [{"reason": "duplicate"}]}})
            cal[body["id"]] = {**body, "status": "confirmed"}
            if self.store_then_fail:  # Google stored it but the answer never arrived
                self.store_then_fail = False
                return httpx.Response(503, text="backend error")
            return httpx.Response(200, json=cal[body["id"]])
        if request.method == "PUT":
            if event_id not in cal and event_id not in gone:
                return httpx.Response(404, json={"error": {"code": 404}})
            gone.discard(event_id)
            cal[event_id] = {**body, "id": event_id}
            return httpx.Response(200, json=cal[event_id])
        assert request.method == "DELETE"
        if event_id in cal:
            del cal[event_id]
            gone.add(event_id)
            return httpx.Response(204)
        return httpx.Response(410 if event_id in gone else 404, json={"error": {"code": 410}})


@pytest.fixture
async def gcal() -> AsyncIterator[GoogleCalendars]:
    fake = GoogleCalendars()
    google.set_transport(httpx.MockTransport(fake.handler))
    yield fake
    google.set_transport(None)


async def export_all() -> int:
    total = 0
    while handled := await google_export.process_exports(get_sessionmaker(), get_settings()):
        total += handled
        assert total < 200
    return total


async def rows() -> list[CalendarGoogleExport]:
    async with get_sessionmaker()() as session:
        return list(
            await session.scalars(select(CalendarGoogleExport).order_by(CalendarGoogleExport.created_at))
        )


async def make_due() -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            update(CalendarGoogleExport).values(available_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()


def copy_of(fake: GoogleCalendars, sub: str, event_id: str) -> dict[str, Any] | None:
    return next(
        (
            e
            for e in fake.calendar(sub).values()
            if e["extendedProperties"]["private"]["edtech_event_id"] == event_id
        ),
        None,
    )


# --------------------------------------------------------------------------- meetings


async def test_copies_follow_the_meeting_without_duplicates_or_echo(
    client: AsyncTestClient[Any], gcal: GoogleCalendars
) -> None:
    t = await team(client)
    for name in ("anna", "bob", "dora"):
        assert (await connect(client, t.h[name], gcal, sub=f"g-{name}")).status_code == 200
    resp = await client.post(
        EVENTS,
        json=meeting(
            attendee_ids=[t.ids["bob"], t.ids["carl"]],
            start_at=START.isoformat(),
            end_at=(START + timedelta(minutes=30)).isoformat(),
            custom_meeting_url="https://telemost.example/j/1",
            description="Повестка",
        ),
        headers=t.h["anna"],
    )
    event_id = resp.json()["id"]
    # the organizer and Bob are connected; Carl is not
    assert sorted(r.user_id.hex for r in await rows()) == sorted(
        uuid.UUID(t.ids[n]).hex for n in ("anna", "bob")
    )
    assert await export_all() == 2
    anna_copy, bob_copy = copy_of(gcal, "g-anna", event_id), copy_of(gcal, "g-bob", event_id)
    assert anna_copy is not None and bob_copy is not None and gcal.calendar("g-carl") == {}
    assert anna_copy["id"] == google_export.google_event_id(uuid.UUID(event_id), uuid.UUID(t.ids["anna"]))
    assert anna_copy["id"] != bob_copy["id"]
    assert anna_copy["summary"] == "Разбор урока по облачной архитектуре"
    assert anna_copy["start"] == {
        "dateTime": START.astimezone(MSK).isoformat(),
        "timeZone": "Europe/Moscow",
    }
    assert anna_copy["location"] == "https://telemost.example/j/1" and anna_copy["transparency"] == "opaque"
    assert (
        "Повестка" in anna_copy["description"] and f"/calendar?event={event_id}" in anna_copy["description"]
    )
    assert anna_copy["extendedProperties"]["private"] == {
        "edtech_event_id": event_id,
        "edtech_version": "1",
        "edtech_type": "internal_meeting",
    }
    assert all(r.exported and r.exported_version == 1 for r in await rows())

    # Bob's copy is written directly, so his letter has no .ics; Carl's has
    async with get_sessionmaker()() as session:
        letters = {
            t.recipient_email: build_message(t)
            for t in await session.scalars(select(EmailTask).where(EmailTask.template == "calendar_invite"))
        }
    assert {p.get_content_type() for p in letters["bob@example.com"].walk()} == {"text/plain"}
    assert "добавлена в ваш Google-календарь" in letters["bob@example.com"].get_content()
    assert "text/calendar" in {p.get_content_type() for p in letters["carl@example.com"].walk()}

    # nothing changed: nothing is written
    writes = len(gcal.writes)
    assert await export_all() == 0 and len(gcal.writes) == writes

    # importing Anna's Google calendar does not bring the copy back as a "Google event"
    async with get_sessionmaker()() as session:
        await session.execute(text("UPDATE calendar_google_sync_jobs SET available_at = now()"))
        await session.commit()
    while await google_sync.process_next_job(get_sessionmaker(), get_settings()):
        pass
    async with get_sessionmaker()() as session:
        assert (
            await session.scalars(select(CalendarEvent).where(CalendarEvent.type == "external_google"))
        ).all() == []

    async def change(version: int, **fields: Any) -> None:
        r = await client.patch(
            f"{EVENTS}/{event_id}", json={"version": version, **fields}, headers=t.h["anna"]
        )
        assert r.status_code == 200, r.text

    await change(
        1,
        title="Разбор перенесён",
        start_at=(START + timedelta(hours=1)).isoformat(),
        end_at=(START + timedelta(hours=2)).isoformat(),
    )
    assert await export_all() == 2
    assert {(sub, method) for sub, method, _ in gcal.writes[writes:]} == {("g-anna", "PUT"), ("g-bob", "PUT")}
    assert copy_of(gcal, "g-bob", event_id)["summary"] == "Разбор перенесён"  # type: ignore[index]
    assert copy_of(gcal, "g-bob", event_id)["extendedProperties"]["private"]["edtech_version"] == "2"  # type: ignore[index]
    assert len(gcal.calendar("g-bob")) == 1

    # Bob declines: his copy goes; he accepts again: it comes back (the deleted id is reused)
    await client.post(f"{EVENTS}/{event_id}/rsvp", json={"status": "declined"}, headers=t.h["bob"])
    await export_all()
    assert gcal.calendar("g-bob") == {} and copy_of(gcal, "g-anna", event_id) is not None
    assert [r.user_id for r in await rows()] == [uuid.UUID(t.ids["anna"])]
    await client.post(f"{EVENTS}/{event_id}/rsvp", json={"status": "accepted"}, headers=t.h["bob"])
    await export_all()
    assert copy_of(gcal, "g-bob", event_id) is not None and len(gcal.calendar("g-bob")) == 1
    assert [m for _, m, _ in gcal.writes[-2:]] == ["POST", "PUT"]  # 409 on insert, then update

    # Bob is taken off, Dora is added
    await change(2, attendee_ids=[t.ids["carl"], t.ids["dora"]])
    await export_all()
    assert gcal.calendar("g-bob") == {} and copy_of(gcal, "g-dora", event_id) is not None

    # cancelled: every copy leaves Google, the bookkeeping is cleared
    assert (await client.delete(f"{EVENTS}/{event_id}", headers=t.h["anna"])).status_code == 204
    await export_all()
    assert all(gcal.calendar(sub) == {} for sub in ("g-anna", "g-bob", "g-dora"))
    assert await rows() == []


async def test_retries_partial_success_and_lost_access(
    client: AsyncTestClient[Any], gcal: GoogleCalendars
) -> None:
    t = await team(client)
    for name in ("anna", "bob"):
        assert (await connect(client, t.h[name], gcal, sub=f"g-{name}")).status_code == 200
    resp = await client.post(
        EVENTS,
        json=meeting(start_at=START.isoformat(), end_at=(START + timedelta(hours=1)).isoformat()),
        headers=t.h["anna"],
    )
    event_id = resp.json()["id"]

    # Google is down: the copy waits and is written later, once
    gcal.fail_next = [httpx.Response(503, text="unavailable")]
    assert await export_all() == 1
    (row,) = await rows()
    assert (row.exported, row.attempts, row.last_error) == (False, 1, "google_unavailable")
    assert row.available_at > datetime.now(UTC) + timedelta(seconds=20)
    await make_due()
    await export_all()
    assert len(gcal.calendar("g-anna")) == 1 and (await rows())[0].exported

    # Google stored the change but the answer was lost: the retry finds it instead of adding another
    await client.patch(
        f"{EVENTS}/{event_id}", json={"version": 1, "attendee_ids": [t.ids["bob"]]}, headers=t.h["anna"]
    )
    gcal.store_then_fail = True
    await export_all()
    await make_due()
    await export_all()
    assert len(gcal.calendar("g-bob")) == 1 and all(r.exported for r in await rows())

    # Google rejects the access token once: it is refreshed and the write repeated
    refreshes = gcal.refresh_calls
    gcal.fail_next = [httpx.Response(401, json={"error": {"code": 401}})]
    await client.patch(f"{EVENTS}/{event_id}", json={"version": 2, "title": "Новое"}, headers=t.h["anna"])
    await export_all()
    assert gcal.refresh_calls == refreshes + 1
    assert copy_of(gcal, "g-anna", event_id)["summary"] == "Новое"  # type: ignore[index]
    assert copy_of(gcal, "g-bob", event_id)["summary"] == "Новое"  # type: ignore[index]

    # the calendar permission was taken away: Anna has to reconnect, and then her copy is caught up
    gcal.fail_next = [
        httpx.Response(403, json={"error": {"errors": [{"reason": "insufficientPermissions"}]}})
    ]
    await client.patch(f"{EVENTS}/{event_id}", json={"version": 3, "title": "Ещё новее"}, headers=t.h["anna"])
    await export_all()
    (stuck,) = [r for r in await rows() if r.last_error]
    assert (stuck.last_error, stuck.exported_version) == ("access_lost", 3)
    stuck_name, other_name = ("anna", "bob") if stuck.user_id == uuid.UUID(t.ids["anna"]) else ("bob", "anna")
    assert (await client.get(f"{BASE}/status", headers=t.h[stuck_name])).json()[
        "status"
    ] == "reconnect_required"
    assert copy_of(gcal, f"g-{other_name}", event_id)["summary"] == "Ещё новее"  # type: ignore[index]
    assert copy_of(gcal, f"g-{stuck_name}", event_id)["summary"] == "Новое"  # type: ignore[index]
    assert (await connect(client, t.h[stuck_name], gcal, sub=f"g-{stuck_name}")).status_code == 200
    await export_all()
    assert copy_of(gcal, f"g-{stuck_name}", event_id)["summary"] == "Ещё новее"  # type: ignore[index]

    # after disconnecting nothing more is written for Bob; what was there stays in his Google
    await client.delete(f"{BASE}/disconnect", headers=t.h["bob"])
    writes = len(gcal.writes)
    await client.patch(
        f"{EVENTS}/{event_id}", json={"version": 4, "title": "После отключения"}, headers=t.h["anna"]
    )
    await export_all()
    assert {sub for sub, _, _ in gcal.writes[writes:]} == {"g-anna"}
    assert copy_of(gcal, "g-bob", event_id)["summary"] == "Ещё новее"  # type: ignore[index]


# --------------------------------------------------------------------------- study slots and connecting later


async def test_study_slots_and_connecting_later(client: AsyncTestClient[Any], gcal: GoogleCalendars) -> None:
    t = await team(client)
    lesson_id, _ = await assign(t.org, t.ids["anna"])
    slot = await client.post(
        EVENTS,
        json={"type": "study_slot", "lesson_id": lesson_id, "start_at": START.isoformat()},
        headers=t.h["anna"],
    )
    slot_id = slot.json()["id"]
    invited = await client.post(
        EVENTS,
        json=meeting(
            attendee_ids=[t.ids["anna"]],
            start_at=(START + DAYS).isoformat(),
            end_at=(START + DAYS + timedelta(hours=1)).isoformat(),
        ),
        headers=t.h["bob"],
    )
    declined = await client.post(
        EVENTS,
        json=meeting(
            title="Не пойду",
            attendee_ids=[t.ids["anna"]],
            start_at=START.isoformat(),
            end_at=(START + timedelta(hours=1)).isoformat(),
        ),
        headers=t.h["bob"],
    )
    await client.post(
        f"{EVENTS}/{declined.json()['id']}/rsvp", json={"status": "declined"}, headers=t.h["anna"]
    )
    past = await client.post(
        EVENTS,
        json=meeting(
            title="Прошлая",
            attendee_ids=[t.ids["anna"]],
            start_at="2026-01-10T10:00:00+03:00",
            end_at="2026-01-10T11:00:00+03:00",
        ),
        headers=t.h["bob"],
    )
    assert await rows() == []  # nobody is connected yet

    # connecting brings the upcoming events that are hers: the slot and the accepted-or-unanswered meeting
    assert (await connect(client, t.h["anna"], gcal, sub="g-anna")).status_code == 200
    await export_all()
    exported = {
        e["extendedProperties"]["private"]["edtech_event_id"] for e in gcal.calendar("g-anna").values()
    }
    assert exported == {slot_id, invited.json()["id"]}
    assert past.json()["id"] not in exported
    slot_copy = copy_of(gcal, "g-anna", slot_id)
    assert slot_copy is not None and slot_copy["summary"] == "Обучение: Охрана труда"
    assert f"/lessons/{lesson_id}" in slot_copy["description"]
    assert slot_copy["extendedProperties"]["private"]["edtech_type"] == "study_slot"

    # a moved slot moves in Google; a deleted lesson takes the slot and its copy with it
    r = await client.patch(
        f"{EVENTS}/{slot_id}",
        json={
            "version": 1,
            "start_at": (START + timedelta(hours=3)).isoformat(),
            "end_at": (START + timedelta(hours=3, minutes=30)).isoformat(),
        },
        headers=t.h["anna"],
    )
    assert r.status_code == 200
    await export_all()
    assert copy_of(gcal, "g-anna", slot_id)["start"]["dateTime"].startswith(
        (START + timedelta(hours=3)).astimezone(MSK).isoformat()[:16]
    )  # type: ignore[index]
    async with get_sessionmaker()() as session:
        await session.execute(text("DELETE FROM lessons WHERE id = :id"), {"id": uuid.UUID(lesson_id)})
        await session.commit()
        assert await session.get(CalendarEvent, uuid.UUID(slot_id)) is None
        assert await session.get(Lesson, uuid.UUID(lesson_id)) is None
    orphan = [r for r in await rows() if r.event_id is None]
    assert len(orphan) == 1 and orphan[0].exported
    await export_all()
    assert copy_of(gcal, "g-anna", slot_id) is None
    assert [r.event_id for r in await rows()] == [uuid.UUID(invited.json()["id"])]


DAYS = timedelta(days=1)
