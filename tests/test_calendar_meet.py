"""Corporate calendar: Google Meet links and external links (task 18).

The fake adds conferences to the per-account fake calendars: a createRequest makes one conference per
requestId (a repeated request gets the same one), its status can be success, pending or failure,
conferenceDataVersion=0 keeps an existing conference and version 1 without conferenceData removes it.
"""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import select, text

from app.config import get_settings
from app.db.models import CalendarEvent, EmailTask
from app.db.session import get_sessionmaker
from app.domains.calendar import google, meet
from app.domains.notifications.email import build_message
from tests.test_calendar_google import BASE, connect
from tests.test_calendar_google_export import API_PATH, START, GoogleCalendars, copy_of, export_all
from tests.test_calendar_meetings import EVENTS, meeting, team


class MeetCalendars(GoogleCalendars):
    def __init__(self) -> None:
        super().__init__()
        self.mode = "success"
        self.conferences: dict[str, str] = {}  # requestId -> conference id
        self.conference_requests: list[tuple[str, str]] = []  # (method, conferenceDataVersion)

    def _conference(self, request_id: str, status: str) -> dict[str, Any]:
        conference_id = self.conferences.setdefault(request_id, f"abc-defg-{len(self.conferences) + 1:03d}")
        data: dict[str, Any] = {
            "createRequest": {"requestId": request_id, "status": {"statusCode": status}},
            "conferenceSolution": {"key": {"type": "hangoutsMeet"}},
        }
        if status == "success":
            data["conferenceId"] = conference_id
            data["entryPoints"] = [
                {"entryPointType": "video", "uri": f"https://meet.google.com/{conference_id}"},
                {"entryPointType": "phone", "uri": "tel:+1-555-0100"},
            ]
        return data

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "www.googleapis.com":
            return await super().handler(request)
        sub = self.owner_of_token.get(request.headers.get("Authorization", "").removeprefix("Bearer "))
        params = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        event_id = request.url.path.removeprefix(API_PATH).strip("/")
        if request.method == "GET" and event_id:  # events.get: the poll
            item = self.calendar(sub or "").get(event_id)
            if item is None:
                return httpx.Response(404, json={"error": {"code": 404}})
            conference = item.get("conferenceData") or {}
            request_id = (conference.get("createRequest") or {}).get("requestId")
            if (
                request_id
                and conference["createRequest"]["status"]["statusCode"] == "pending"
                and self.mode != "pending"
            ):
                item["conferenceData"] = self._conference(request_id, self.mode)
            return httpx.Response(200, json=item)
        if request.method not in ("POST", "PUT") or sub is None:
            return await super().handler(request)
        body = json.loads(request.content)
        target = event_id or body.get("id", "")
        previous = (self.calendar(sub).get(target) or {}).get("conferenceData")
        response = await super().handler(request)
        if response.status_code != 200:
            return response
        item = self.calendar(sub)[target]
        version = params.get("conferenceDataVersion", "0")
        self.conference_requests.append((request.method, version))
        create = (body.get("conferenceData") or {}).get("createRequest")
        if version == "1" and create:
            item["conferenceData"] = self._conference(create["requestId"], self.mode)
        elif version == "1":
            item.pop("conferenceData", None)
        elif previous:
            item["conferenceData"] = previous  # version 0 leaves the conference alone
        else:
            item.pop("conferenceData", None)
        return httpx.Response(200, json=item)


@pytest.fixture
async def gmeet() -> AsyncIterator[MeetCalendars]:
    fake = MeetCalendars()
    google.set_transport(httpx.MockTransport(fake.handler))
    yield fake
    google.set_transport(None)


async def create_meet(
    client: AsyncTestClient[Any], headers: dict[str, str], *attendees: str, **extra: Any
) -> dict[str, Any]:
    resp = await client.post(
        EVENTS,
        json=meeting(
            attendee_ids=list(attendees),
            start_at=START.isoformat(),
            end_at=(START + timedelta(minutes=30)).isoformat(),
            auto_create_google_meet=True,
            **extra,
        ),
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def event_row(event_id: str) -> CalendarEvent:
    async with get_sessionmaker()() as session:
        event = await session.get(CalendarEvent, uuid.UUID(event_id))
    assert event is not None
    return event


async def letters(template: str) -> list[EmailTask]:
    async with get_sessionmaker()() as session:
        return list(
            await session.scalars(
                select(EmailTask).where(EmailTask.template == template).order_by(EmailTask.created_at)
            )
        )


# --------------------------------------------------------------------------- the link


async def test_meet_link_is_made_once_and_reaches_everybody(
    client: AsyncTestClient[Any], gmeet: MeetCalendars
) -> None:
    t = await team(client)
    for name in ("anna", "bob"):
        assert (await connect(client, t.h[name], gmeet, sub=f"g-{name}")).status_code == 200
    created = await create_meet(client, t.h["anna"], t.ids["bob"], t.ids["carl"])
    event_id = created["id"]
    assert (
        created["conference"] == {"provider": "google_meet", "status": "pending"}
        and created["meeting_url"] is None
    )
    # the invitation goes out at once and says the link is on its way
    (carl_invite,) = [x for x in await letters("calendar_invite") if x.recipient_email == "carl@example.com"]
    assert "ссылка Google Meet создаётся" in build_message(carl_invite).get_body(("plain",)).get_content()

    # the Google lost the answer to the first write: the retry gets the same conference, not a second one
    gmeet.store_then_fail = True
    await export_all()
    async with get_sessionmaker()() as session:
        await session.execute(
            text("UPDATE calendar_google_exports SET available_at = now() - interval '1 second'")
        )
        await session.commit()
    await export_all()
    assert len(gmeet.conferences) == 1
    link = f"https://meet.google.com/{next(iter(gmeet.conferences.values()))}"

    shown = (await client.get(f"{EVENTS}/{event_id}", headers=t.h["anna"])).json()
    assert shown["conference"] == {"provider": "google_meet", "status": "ready"}
    assert shown["meeting_url"] == link and shown["version"] == 2
    assert (await client.get(f"{EVENTS}/{event_id}", headers=t.h["bob"])).json()["meeting_url"] == link
    # the organizer's copy holds the conference; Bob's copy has the link as its place; Carl got it by mail
    assert copy_of(gmeet, "g-anna", event_id)["conferenceData"]["conferenceId"] == next(
        iter(gmeet.conferences.values())
    )  # type: ignore[index]
    assert copy_of(gmeet, "g-bob", event_id)["location"] == link  # type: ignore[index]
    assert "conferenceData" not in copy_of(gmeet, "g-bob", event_id)  # type: ignore[operator]
    updates = {x.recipient_email: build_message(x) for x in await letters("calendar_update")}
    assert set(updates) == {"bob@example.com", "carl@example.com"}
    assert link in updates["carl@example.com"].get_body(("plain",)).get_content()
    ics_part = next(p for p in updates["carl@example.com"].walk() if p.get_content_type() == "text/calendar")
    assert f"LOCATION:{link}" in ics_part.get_content().replace("\r\n ", "")

    # later changes keep the conference on the organizer's copy (written with conferenceDataVersion=0)
    await client.patch(
        f"{EVENTS}/{event_id}", json={"version": 2, "title": "Созвон по уроку"}, headers=t.h["anna"]
    )
    await export_all()
    assert copy_of(gmeet, "g-anna", event_id)["conferenceData"]["conferenceId"] == next(
        iter(gmeet.conferences.values())
    )  # type: ignore[index]
    assert ("PUT", "0") in gmeet.conference_requests and len(gmeet.conferences) == 1
    # asking again for a Meet that exists changes nothing
    resp = await client.patch(
        f"{EVENTS}/{event_id}", json={"version": 3, "auto_create_google_meet": True}, headers=t.h["anna"]
    )
    assert resp.json()["version"] == 3 and resp.json()["meeting_url"] == link


async def test_pending_failed_and_timed_out_requests(
    client: AsyncTestClient[Any], gmeet: MeetCalendars, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = await team(client)
    assert (await connect(client, t.h["anna"], gmeet, sub="g-anna")).status_code == 200
    sm, settings = get_sessionmaker(), get_settings()

    # Google answers "pending": the worker asks again until the link is there
    gmeet.mode = "pending"
    slow = await create_meet(client, t.h["anna"], t.ids["bob"])
    await export_all()
    assert (await event_row(slow["id"])).conference_state == "pending"
    assert await meet.poll(sm, settings) == 0
    gmeet.mode = "success"
    assert await meet.poll(sm, settings) == 1
    ready = await event_row(slow["id"])
    assert (
        ready.conference_state == "ready"
        and ready.meeting_url
        and ready.meeting_url.startswith("https://meet.google.com/")
    )

    # Google refuses: the meeting says so; the organizer can use their own link or ask again
    gmeet.mode = "failure"
    refused = await create_meet(client, t.h["anna"], t.ids["bob"], title="Отказ Google")
    await export_all()
    shown = (await client.get(f"{EVENTS}/{refused['id']}", headers=t.h["anna"])).json()
    assert (
        shown["conference"] == {"provider": "google_meet", "status": "failed"}
        and shown["meeting_url"] is None
    )
    assert shown["version"] == 1
    gmeet.mode = "success"
    resp = await client.patch(
        f"{EVENTS}/{refused['id']}", json={"version": 1, "auto_create_google_meet": True}, headers=t.h["anna"]
    )
    assert resp.json()["conference"]["status"] == "pending"
    await export_all()
    shown = (await client.get(f"{EVENTS}/{refused['id']}", headers=t.h["anna"])).json()
    assert (
        shown["conference"]["status"] == "ready" and len(gmeet.conferences) == 3
    )  # a new request, a new conference

    # no answer within the timeout: given up
    gmeet.mode = "pending"
    stuck = await create_meet(client, t.h["anna"], title="Зависший запрос")
    await export_all()
    async with sm() as session:
        await session.execute(
            text("UPDATE calendar_events SET updated_at = now() - interval '1 hour' WHERE id = :id"),
            {"id": uuid.UUID(stuck["id"])},
        )
        await session.commit()
    assert await meet.poll(sm, settings) == 1
    assert (await event_row(stuck["id"])).conference_state == "failed"

    # the organizer disconnects Google while the request waits: no Meet can be made
    waiting = await create_meet(client, t.h["anna"], title="Без Google")
    await client.delete(f"{BASE}/disconnect", headers=t.h["anna"])
    assert await meet.poll(sm, settings) == 1
    assert (await event_row(waiting["id"])).conference_state == "failed"
    # ...and new Meet requests are refused with an explanation
    resp = await client.post(EVENTS, json=meeting(auto_create_google_meet=True), headers=t.h["anna"])
    assert (resp.status_code, resp.json()["code"]) == (409, "GOOGLE_NOT_CONNECTED")


async def test_switching_between_meet_and_own_link(
    client: AsyncTestClient[Any], gmeet: MeetCalendars
) -> None:
    t = await team(client)
    assert (await connect(client, t.h["anna"], gmeet, sub="g-anna")).status_code == 200
    created = await create_meet(client, t.h["anna"], t.ids["bob"])
    event_id = created["id"]
    await export_all()
    assert (await event_row(event_id)).conference_state == "ready"

    # the organizer's own link replaces the Meet, in the meeting and on the organizer's Google copy
    resp = await client.patch(
        f"{EVENTS}/{event_id}",
        json={"version": 2, "custom_meeting_url": "https://telemost.yandex.ru/j/1"},
        headers=t.h["anna"],
    )
    assert resp.status_code == 200 and resp.json()["conference"] is None
    assert resp.json()["meeting_url"] == "https://telemost.yandex.ru/j/1"
    await export_all()
    anna_copy = copy_of(gmeet, "g-anna", event_id)
    assert (
        anna_copy is not None
        and "conferenceData" not in anna_copy
        and anna_copy["location"] == "https://telemost.yandex.ru/j/1"
    )
    assert ("PUT", "1") in gmeet.conference_requests
    row = await event_row(event_id)
    assert (row.conference_state, row.conference_request_id) == (None, None)

    # both kinds of link at once, and a Meet for an organizer without Google, are refused
    resp = await client.patch(
        f"{EVENTS}/{event_id}",
        json={"version": 3, "auto_create_google_meet": True, "custom_meeting_url": "https://zoom.us/j/1"},
        headers=t.h["anna"],
    )
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (422, "MEETING_URL_CONFLICT")
    carls = await client.post(EVENTS, json=meeting(attendee_ids=[t.ids["bob"]]), headers=t.h["carl"])
    resp = await client.patch(
        f"{EVENTS}/{carls.json()['id']}",
        json={"version": 1, "auto_create_google_meet": True},
        headers=t.h["carl"],
    )
    assert (resp.status_code, resp.json()["code"]) == (409, "GOOGLE_NOT_CONNECTED")
    # without Google a Zoom / Telemost / SaluteJazz link works as before
    resp = await client.patch(
        f"{EVENTS}/{carls.json()['id']}",
        json={"version": 1, "custom_meeting_url": "https://salutejazz.ru/abc"},
        headers=t.h["carl"],
    )
    assert resp.json()["meeting_url"] == "https://salutejazz.ru/abc" and resp.json()["conference"] is None

    # asking for a Meet while a request is pending and then taking it back leaves no conference behind
    gmeet.mode = "pending"
    resp = await client.patch(
        f"{EVENTS}/{event_id}", json={"version": 3, "auto_create_google_meet": True}, headers=t.h["anna"]
    )
    assert resp.json()["conference"]["status"] == "pending" and resp.json()["meeting_url"] is None
    await export_all()
    resp = await client.patch(
        f"{EVENTS}/{event_id}", json={"version": 4, "custom_meeting_url": None}, headers=t.h["anna"]
    )
    assert resp.json()["conference"] is None
    await export_all()
    assert "conferenceData" not in copy_of(gmeet, "g-anna", event_id)  # type: ignore[operator]
    assert (await event_row(event_id)).conference_state is None
    async with get_sessionmaker()() as session:
        await session.execute(text("UPDATE calendar_events SET updated_at = now() - interval '1 hour'"))
        await session.commit()
    assert await meet.poll(get_sessionmaker(), get_settings()) == 0  # nothing left waiting
