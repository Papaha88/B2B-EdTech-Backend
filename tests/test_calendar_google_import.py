"""Corporate calendar: initial import of a connected Google calendar and its cursor (task 14).

The fake extends the OAuth fake of test_calendar_google with the Calendar API `events.list`:
time window, pages, recurring instances, nextSyncToken, injected failures.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import select, text, update

from app.config import get_settings
from app.db.models import CalendarEvent, CalendarGoogleAccount, CalendarGoogleSyncJob
from app.db.session import get_sessionmaker
from app.domains.calendar import google, google_sync
from tests.conftest import events, register
from tests.test_calendar import add_event
from tests.test_calendar_google import BASE, FakeGoogle, connect

NOW = datetime.now(UTC).replace(microsecond=0)
DAY = timedelta(days=1)


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def timed(event_id: str, start: datetime, minutes: int = 60, **extra: Any) -> dict[str, Any]:
    return {
        "id": event_id,
        "status": "confirmed",
        "summary": f"Событие {event_id}",
        "etag": f'"{event_id}-1"',
        "updated": iso(NOW),
        "iCalUID": f"{event_id}@google.com",
        "start": {"dateTime": iso(start), "timeZone": "Europe/Moscow"},
        "end": {"dateTime": iso(start + timedelta(minutes=minutes)), "timeZone": "Europe/Moscow"},
        **extra,
    }


def all_day(event_id: str, first: date, days: int = 1, **extra: Any) -> dict[str, Any]:
    return {
        "id": event_id,
        "status": "confirmed",
        "summary": f"Весь день {event_id}",
        "etag": f'"{event_id}-1"',
        "start": {"date": first.isoformat()},
        "end": {"date": (first + timedelta(days=days)).isoformat()},
        "transparency": "transparent",  # Google's default for all-day events
        **extra,
    }


class FakeCalendar(FakeGoogle):
    def __init__(self) -> None:
        super().__init__()
        self.items: dict[str, dict[str, Any]] = {}
        self.time_zone = "Europe/Moscow"
        self.list_requests: list[dict[str, str]] = []
        self.fail: dict[int, httpx.Response] = {}  # request number -> forced answer
        self.reject_next_token = False
        self.give_sync_token = True
        self.sync_tokens = 0
        self.on_request: Any = None

    def put(self, *items: dict[str, Any]) -> None:
        for item in items:
            self.items[item["id"]] = item

    @staticmethod
    def _bounds(item: dict[str, Any]) -> tuple[datetime, datetime]:
        def one(side: dict[str, Any]) -> datetime:
            if "date" in side:
                return datetime.combine(date.fromisoformat(side["date"]), datetime.min.time(), UTC)
            return datetime.fromisoformat(side["dateTime"])

        return one(item["start"]), one(item["end"])

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "www.googleapis.com":
            return await super().handler(request)
        assert request.url.path == "/calendar/v3/calendars/primary/events", request.url
        params = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        self.list_requests.append(params)
        number = len(self.list_requests)
        if self.on_request is not None:
            await self.on_request(number)
        if number in self.fail:
            return self.fail[number]
        auth = request.headers.get("Authorization", "")
        if self.reject_next_token or auth.removeprefix("Bearer ") not in self.issued:
            self.reject_next_token = False
            return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED"}})
        time_min = datetime.fromisoformat(params["timeMin"])
        time_max = datetime.fromisoformat(params["timeMax"])
        matching = [
            item
            for item in self.items.values()
            if self._bounds(item)[1] > time_min and self._bounds(item)[0] < time_max
        ]
        size = int(params["maxResults"])
        offset = int(params.get("pageToken", "0"))
        page = matching[offset : offset + size]
        body: dict[str, Any] = {"timeZone": self.time_zone, "items": page}
        if offset + size < len(matching):
            body["nextPageToken"] = str(offset + size)
        elif self.give_sync_token:
            self.sync_tokens += 1
            body["nextSyncToken"] = f"sync-{self.sync_tokens}"
        return httpx.Response(200, json=body)


@pytest.fixture
async def cal() -> AsyncIterator[FakeCalendar]:
    fake = FakeCalendar()
    google.set_transport(httpx.MockTransport(fake.handler))
    yield fake
    google.set_transport(None)


async def run_jobs() -> int:
    ran = 0
    while await google_sync.process_next_job(get_sessionmaker(), get_settings()):
        ran += 1
        assert ran < 20
    return ran


async def account_of(user_id: str) -> CalendarGoogleAccount:
    async with get_sessionmaker()() as session:
        account = await session.scalar(
            select(CalendarGoogleAccount).where(CalendarGoogleAccount.user_id == uuid.UUID(user_id))
        )
    assert account is not None
    return account


async def jobs() -> list[CalendarGoogleSyncJob]:
    async with get_sessionmaker()() as session:
        return list(
            await session.scalars(select(CalendarGoogleSyncJob).order_by(CalendarGoogleSyncJob.created_at))
        )


async def google_copies(user_id: str) -> dict[str, CalendarEvent]:
    async with get_sessionmaker()() as session:
        rows = await session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.owner_id == uuid.UUID(user_id), CalendarEvent.type == "external_google"
            )
        )
        return {e.external_event_id or "": e for e in rows}


async def make_due() -> None:
    async with get_sessionmaker()() as session:
        await session.execute(update(CalendarGoogleSyncJob).values(available_at=datetime.now(UTC) - DAY))
        await session.commit()


def window(days: int = 7) -> dict[str, str]:
    return {"start": iso(NOW - days * DAY), "end": iso(NOW + days * DAY)}


# --------------------------------------------------------------------------- parsing


def test_google_event_shapes() -> None:
    moscow = "Europe/Moscow"
    start = datetime(2026, 10, 26, 7, 0, tzinfo=UTC)
    event = google_sync.parse_event(
        {
            **timed("a", start),
            "start": {"dateTime": "2026-10-26T10:00:00+03:00", "timeZone": "Asia/Vladivostok"},
        },
        moscow,
    )
    assert isinstance(event, google_sync.ImportedEvent)
    assert (event.start_at, event.end_at, event.timezone, event.all_day) == (
        start,
        datetime(2026, 10, 26, 8, 0, tzinfo=UTC),
        "Asia/Vladivostok",
        False,
    )
    # an unknown zone of the event falls back to the calendar's
    bad_zone = google_sync.parse_event(
        {**timed("b", start), "start": {"dateTime": iso(start), "timeZone": "Mars/Base"}}, moscow
    )
    assert isinstance(bad_zone, google_sync.ImportedEvent) and bad_zone.timezone == moscow
    # all-day: local dates of the calendar's zone, end exclusive
    vacation = google_sync.parse_event(all_day("c", date(2026, 10, 27), days=2), "Asia/Vladivostok")
    assert isinstance(vacation, google_sync.ImportedEvent) and vacation.all_day and not vacation.is_busy
    assert (vacation.start_date, vacation.end_date) == (date(2026, 10, 27), date(2026, 10, 29))
    assert vacation.start_at == datetime(2026, 10, 26, 14, 0, tzinfo=UTC)  # Vladivostok midnight
    # a zero-length reminder becomes one minute and occupies nothing
    reminder = google_sync.parse_event(timed("d", start, minutes=0), moscow)
    assert isinstance(reminder, google_sync.ImportedEvent)
    assert reminder.end_at - reminder.start_at == timedelta(minutes=1) and not reminder.is_busy
    declined = google_sync.parse_event(
        timed("e", start, attendees=[{"self": True, "responseStatus": "declined"}]), moscow
    )
    assert isinstance(declined, google_sync.ImportedEvent) and not declined.is_busy
    untitled = google_sync.parse_event({**timed("f", start), "summary": "  "}, moscow)
    assert isinstance(untitled, google_sync.ImportedEvent) and untitled.title == "(без названия)"
    meet = google_sync.parse_event(
        timed(
            "g",
            start,
            conferenceData={"entryPoints": [{"entryPointType": "video", "uri": "https://meet.google.com/x"}]},
        ),
        moscow,
    )
    assert isinstance(meet, google_sync.ImportedEvent) and meet.meeting_url == "https://meet.google.com/x"
    assert (
        google_sync.parse_event(timed("h", start, hangoutLink="javascript:alert(1)"), moscow).meeting_url
        is None
    )  # type: ignore[union-attr]
    for removed in (
        {**timed("i", start), "status": "cancelled"},
        timed("j", start, extendedProperties={"private": {"edtech_event_id": str(uuid.uuid4())}}),
        timed("k", start, eventType="workingLocation"),
        all_day("l", date(2026, 10, 27), eventType="birthday"),
    ):
        assert google_sync.parse_event(removed, moscow) == "remove"
    assert google_sync.parse_event({"id": "m", "start": {}, "end": {}}, moscow) == "skip"
    assert google_sync.parse_event({"summary": "no id"}, moscow) == "skip"


# --------------------------------------------------------------------------- import


async def test_full_import_pages_shapes_and_repeats(
    client: AsyncTestClient[Any], cal: FakeCalendar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "google_import_page_size", 3)
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")
    today = (NOW + DAY).replace(hour=7, minute=0, second=0)
    cal.put(
        timed(
            "plain", today, description="<b>Повестка</b>", hangoutLink="https://meet.google.com/abc-defg-hij"
        ),
        timed("free", today + timedelta(hours=3), transparency="transparent"),
        timed(
            "declined", today + timedelta(hours=5), attendees=[{"self": True, "responseStatus": "declined"}]
        ),
        all_day("vacation", (today + 2 * DAY).date(), days=2),
        *(timed(f"weekly_{n}", today + n * 7 * DAY, recurringEventId="weekly") for n in range(3)),
        timed("ours", today, extendedProperties={"private": {"edtech_event_id": str(uuid.uuid4())}}),
        timed("office", today, eventType="workingLocation"),
        timed("far_future", NOW + 200 * DAY),
        timed("long_ago", NOW - 60 * DAY),
        timed("last_month", NOW - 20 * DAY),
    )
    meeting = await add_event(
        org.id, anna["id"], title="Планёрка", start_at=today, end_at=today + timedelta(hours=1)
    )

    resp = await connect(client, ah, cal, sub="g-anna")
    assert resp.status_code == 200 and resp.json()["status"] == "syncing"
    assert [(j.status, j.reason, j.kind) for j in await jobs()] == [("queued", "connected", "full")]
    # the list endpoint never waits for Google: before the worker runs nothing is there yet
    assert all(
        e["source"] != "google"
        for e in (await client.get("/api/v1/calendar/events", params=window(), headers=ah)).json()["items"]
    )

    sync_started = datetime.now(UTC)
    assert await run_jobs() == 1
    request = cal.list_requests[0]
    assert request["singleEvents"] == "true" and "syncToken" not in request
    assert datetime.fromisoformat(request["timeMin"]) == pytest.approx(
        sync_started - 30 * DAY, abs=timedelta(minutes=5)
    )  # type: ignore[arg-type]
    assert datetime.fromisoformat(request["timeMax"]) == pytest.approx(
        sync_started + 90 * DAY, abs=timedelta(minutes=5)
    )  # type: ignore[arg-type]
    assert "attendees(self,responseStatus)" in request["fields"] and "email" not in request["fields"]
    # 11 events in the window, 3 per page: every page was read
    assert len(cal.list_requests) == 4 and [r.get("pageToken") for r in cal.list_requests] == [
        None,
        "3",
        "6",
        "9",
    ]

    account = await account_of(anna["id"])
    assert (account.sync_state, account.sync_error, account.sync_token) == ("idle", None, "sync-1")
    assert account.calendar_timezone == "Europe/Moscow" and account.last_synced_at is not None
    assert account.sync_window_start is not None and account.sync_window_end is not None
    assert account.sync_window_end - account.sync_window_start == 120 * DAY
    (job,) = await jobs()
    assert (job.status, job.pages, job.attempts) == ("done", 4, 1)
    imported = await events("calendar.google_imported")
    assert (
        len(imported) == 1
        and imported[0].payload["events"] == 8
        and "Событие" not in str(imported[0].payload)
    )

    copies = await google_copies(anna["id"])
    assert set(copies) == {
        "plain",
        "free",
        "declined",
        "vacation",
        "weekly_0",
        "weekly_1",
        "weekly_2",
        "last_month",
    }
    assert (
        "ours" not in copies
        and "office" not in copies
        and "far_future" not in copies
        and "long_ago" not in copies
    )
    plain = copies["plain"]
    assert plain.title == "Событие plain" and plain.description == "<b>Повестка</b>"
    assert plain.meeting_url == "https://meet.google.com/abc-defg-hij" and plain.timezone == "Europe/Moscow"
    assert (plain.external_calendar_id, plain.external_etag, plain.external_ical_uid) == (
        "primary",
        '"plain-1"',
        "plain@google.com",
    )
    assert copies["vacation"].all_day and copies["vacation"].end_date == (today + 4 * DAY).date()
    assert [copies["free"].is_busy, copies["declined"].is_busy, plain.is_busy] == [False, False, True]

    # the owner sees the events in full, the status says synced
    status = (await client.get(f"{BASE}/status", headers=ah)).json()
    assert (
        status["status"] == "synced"
        and status["calendar_timezone"] == "Europe/Moscow"
        and status["sync_error"] is None
    )
    shown = (await client.get("/api/v1/calendar/events", params=window(), headers=ah)).json()
    google_items = [e for e in shown["items"] if e["source"] == "google"]
    assert {e["title"] for e in google_items} >= {"Событие plain", "Весь день vacation"}
    assert shown["sync"]["google"]["status"] == "synced" and shown["sync"]["google"]["window_end"] is not None
    # a colleague sees busy time only, and Free/Busy now trusts the Google part
    fb = await client.post(
        "/api/v1/calendar/free-busy",
        json={
            "user_ids": [anna["id"]],
            "start_at": iso(today - timedelta(hours=1)),
            "end_at": iso(today + DAY),
        },
        headers=bh,
    )
    person = fb.json()["calendars"][0]
    assert person["external_calendar"] == "synced" and person["external_synced_at"] is not None
    assert [(i["start_at"], i["end_at"]) for i in person["busy"]] == [
        (iso(today), iso(today + timedelta(hours=1)))
    ]
    assert "Событие" not in fb.text and "Повестка" not in fb.text

    # the same import again: nothing duplicated, nothing rewritten
    await google_sync.full_import(
        get_sessionmaker(),
        get_settings(),
        google_sync.AccountRef(
            id=account.id, organization_id=account.organization_id, user_id=account.user_id
        ),
    )
    again = await google_copies(anna["id"])
    assert set(again) == set(copies) and all(again[k].version == 1 for k in again)
    assert (await account_of(anna["id"])).sync_token == "sync-2"

    # Google changed: one renamed, one deleted, one more instance of the series
    cal.items["plain"] = {**cal.items["plain"], "summary": "Планёрка перенесена", "etag": '"plain-2"'}
    del cal.items["weekly_1"]
    cal.put(timed("weekly_3", today + 21 * DAY, recurringEventId="weekly"))
    reconnect = await connect(client, ah, cal, sub="g-anna")
    assert reconnect.json()["status"] == "syncing"
    assert await run_jobs() == 1
    changed = await google_copies(anna["id"])
    assert changed["plain"].title == "Планёрка перенесена" and changed["plain"].version == 2
    assert changed["plain"].id == copies["plain"].id  # the same row, not a new one
    assert "weekly_1" not in changed and "weekly_3" in changed and changed["free"].version == 1
    # platform events and other people's copies are never touched by the import
    async with get_sessionmaker()() as session:
        assert await session.get(CalendarEvent, meeting) is not None
    assert await google_copies(bob["id"]) == {}


async def test_interrupted_import_keeps_the_previous_cursor(
    client: AsyncTestClient[Any], cal: FakeCalendar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "google_import_page_size", 2)
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    start = (NOW + DAY).replace(hour=9, minute=0, second=0)
    cal.put(*(timed(f"e{n}", start + n * timedelta(hours=2)) for n in range(6)))
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    await run_jobs()
    assert (await account_of(anna["id"])).sync_token == "sync-1" and len(await google_copies(anna["id"])) == 6

    # the next import breaks on its second page: e5 was deleted in Google meanwhile
    del cal.items["e5"]
    cal.put({**cal.items["e0"], "summary": "Изменено", "etag": '"e0-2"'})
    cal.fail[len(cal.list_requests) + 2] = httpx.Response(503, text="backend error")
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    assert await run_jobs() == 1
    account = await account_of(anna["id"])
    # page 1 is written, but nothing is swept and the old cursor stays until a complete pass
    assert account.sync_token == "sync-1" and (account.sync_state, account.sync_error) == (
        "pending",
        "google_unavailable",
    )
    copies = await google_copies(anna["id"])
    assert copies["e0"].title == "Изменено" and "e5" in copies
    job = (await jobs())[-1]
    assert (job.status, job.attempts, job.error) == ("queued", 1, "google_unavailable")
    assert job.available_at > datetime.now(UTC) + timedelta(seconds=20)  # backoff
    assert (await client.get(f"{BASE}/status", headers=ah)).json()["status"] == "syncing"
    assert await run_jobs() == 0  # not due yet

    await make_due()
    assert await run_jobs() == 1
    account = await account_of(anna["id"])
    assert (account.sync_state, account.sync_token) == ("idle", "sync-2")
    assert "e5" not in await google_copies(anna["id"])

    # a failure that does not go away: the import gives up and says so
    monkeypatch.setattr(get_settings(), "google_sync_max_attempts", 2)
    base = len(cal.list_requests)
    for n in range(1, 10):
        cal.fail[base + n] = httpx.Response(
            429, json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
        )
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    await run_jobs()
    await make_due()
    await run_jobs()
    job = (await jobs())[-1]
    assert (job.status, job.attempts) == ("failed", 2)
    status = (await client.get(f"{BASE}/status", headers=ah)).json()
    assert (status["status"], status["sync_error"]) == ("error", "google_unavailable")
    fb = await client.post(
        "/api/v1/calendar/free-busy",
        json={"user_ids": [anna["id"]], "start_at": iso(NOW), "end_at": iso(NOW + DAY)},
        headers=ah,
    )
    assert fb.json()["calendars"][0]["external_calendar"] == "stale"
    # the copy from the last good import is kept
    assert len(await google_copies(anna["id"])) == 5

    # Google gave no cursor: the import still completes, the next one will be full again
    cal.fail.clear()
    cal.give_sync_token = False
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    await run_jobs()
    account = await account_of(anna["id"])
    assert (account.sync_state, account.sync_token) == ("idle", None)


async def test_expired_token_lost_access_and_disconnect_during_import(
    client: AsyncTestClient[Any], cal: FakeCalendar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "google_import_page_size", 2)
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")
    start = (NOW + DAY).replace(hour=9, minute=0, second=0)
    cal.put(*(timed(f"e{n}", start + n * timedelta(hours=2)) for n in range(5)))

    # Google rejects the access token once: it is refreshed and the page is asked again
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    cal.reject_next_token = True
    refreshes = cal.refresh_calls
    await run_jobs()
    assert cal.refresh_calls == refreshes + 1
    assert (await account_of(anna["id"])).sync_state == "idle" and len(await google_copies(anna["id"])) == 5

    # the calendar permission is gone: no retries, the user has to connect again
    cal.fail[len(cal.list_requests) + 1] = httpx.Response(
        403, json={"error": {"errors": [{"reason": "insufficientPermissions"}]}}
    )
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    await run_jobs()
    account = await account_of(anna["id"])
    assert (account.status, account.last_error, account.sync_state) == (
        "reconnect_required",
        "access_lost",
        "error",
    )
    assert (await jobs())[-1].status == "failed"
    assert (await client.get(f"{BASE}/status", headers=ah)).json()["status"] == "reconnect_required"
    lost = await events("calendar.google_reconnect_required")
    assert [e.payload["reason"] for e in lost] == ["access_lost"]

    # Bob disconnects while his import is between two pages: nothing comes back afterwards
    assert (await connect(client, bh, cal, sub="g-bob")).status_code == 200
    first_request = len(cal.list_requests) + 1

    async def disconnect_midway(number: int) -> None:
        if number == first_request + 1:
            resp = await client.delete(f"{BASE}/disconnect", headers=bh)
            assert resp.status_code == 200

    cal.on_request = disconnect_midway
    assert await run_jobs() == 1
    cal.on_request = None
    assert await google_copies(bob["id"]) == {}
    async with get_sessionmaker()() as session:
        left = await session.scalar(
            select(CalendarGoogleSyncJob).where(CalendarGoogleSyncJob.user_id == uuid.UUID(bob["id"]))
        )
    assert left is None

    # a worker died in the middle of an import: the job is picked up again later
    assert (await connect(client, bh, cal, sub="g-bob")).status_code == 200
    async with get_sessionmaker()() as session:
        await session.execute(
            text(
                "UPDATE calendar_google_sync_jobs SET status = 'running', attempts = 1, "
                "updated_at = now() - interval '1 hour' WHERE status = 'queued'"
            )
        )
        await session.commit()
    assert await run_jobs() == 1
    assert (await jobs())[-1].status == "done" and len(await google_copies(bob["id"])) == 5
