"""Corporate calendar: incremental Google sync and recovery (task 16).

The fake calendar keeps a change log like Google does: every change gets a sequence number, a sync
token is "sync-<number>", an incremental request returns what changed after it (deletions as
cancelled stubs), and a token can be made invalid (410).
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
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
from tests.test_calendar_google import BASE, FakeGoogle, connect
from tests.test_calendar_google_import import (
    DAY,
    NOW,
    FakeCalendar,
    account_of,
    google_copies,
    iso,
    jobs,
    make_due,
    run_jobs,
    timed,
    window,
)


class SyncCalendar(FakeCalendar):
    def __init__(self) -> None:
        super().__init__()
        self.seq = 0
        self.changed: dict[str, int] = {}
        self.gone: dict[str, int] = {}
        self.expired: set[str] = set()

    def put(self, *items: dict[str, Any]) -> None:
        for item in items:
            self.seq += 1
            self.items[item["id"]] = item
            self.changed[item["id"]] = self.seq
            self.gone.pop(item["id"], None)

    def edit(self, event_id: str, **fields: Any) -> None:
        item = dict(self.items[event_id])
        item.update(fields)
        item["etag"] = f'"{event_id}-{self.seq + 1}"'
        self.put(item)

    def remove(self, *event_ids: str) -> None:
        for event_id in event_ids:
            self.seq += 1
            self.items.pop(event_id, None)
            self.changed.pop(event_id, None)
            self.gone[event_id] = self.seq

    def expire_all_tokens(self) -> None:
        self.expired.update(f"sync-{n}" for n in range(self.seq + 1))

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "www.googleapis.com":
            return await FakeGoogle.handler(self, request)
        params = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        self.list_requests.append(params)
        number = len(self.list_requests)
        if self.on_request is not None:
            await self.on_request(number)
        if number in self.fail:
            return self.fail[number]
        if request.headers.get("Authorization", "").removeprefix("Bearer ") not in self.issued:
            return httpx.Response(401, json={"error": {"code": 401}})
        assert params["singleEvents"] == "true"
        if "syncToken" in params:
            # Google refuses these together with a sync token
            assert not {"timeMin", "timeMax", "orderBy", "q", "updatedMin"} & set(params), params
            token = params["syncToken"]
            if token in self.expired:
                return httpx.Response(
                    410, json={"error": {"code": 410, "errors": [{"reason": "fullSyncRequired"}]}}
                )
            if not token.startswith("sync-"):  # what the real API answers to an unreadable cursor
                return httpx.Response(400, json={"error": {"code": 400, "errors": [{"reason": "invalid"}]}})
            since = int(token.removeprefix("sync-"))
            changes = sorted(
                [(seq, self.items[i]) for i, seq in self.changed.items() if seq > since]
                + [(seq, {"id": i, "status": "cancelled"}) for i, seq in self.gone.items() if seq > since],
                key=lambda pair: pair[0],
            )
            matching = [item for _, item in changes]
        else:
            time_min, time_max = (
                datetime.fromisoformat(params["timeMin"]),
                datetime.fromisoformat(params["timeMax"]),
            )
            matching = [
                item
                for item in self.items.values()
                if self._bounds(item)[1] > time_min and self._bounds(item)[0] < time_max
            ]
        size, offset = int(params["maxResults"]), int(params.get("pageToken", "0"))
        body: dict[str, Any] = {"timeZone": self.time_zone, "items": matching[offset : offset + size]}
        if offset + size < len(matching):
            body["nextPageToken"] = str(offset + size)
        else:
            body["nextSyncToken"] = f"sync-{self.seq}"
        return httpx.Response(200, json=body)


@pytest.fixture
async def cal() -> AsyncIterator[SyncCalendar]:
    fake = SyncCalendar()
    google.set_transport(httpx.MockTransport(fake.handler))
    yield fake
    google.set_transport(None)


async def sync_now(client: AsyncTestClient[Any], headers: dict[str, str]) -> dict[str, Any]:
    resp = await client.post(f"{BASE}/sync", headers=headers)
    assert resp.status_code == 202, resp.text
    return resp.json()


async def age_last_sync(user_id: str, seconds: int) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            update(CalendarGoogleAccount)
            .where(CalendarGoogleAccount.user_id == uuid.UUID(user_id))
            .values(last_synced_at=datetime.now(UTC) - timedelta(seconds=seconds))
        )
        await session.commit()


START = (NOW + DAY).replace(hour=9, minute=0, second=0)


# --------------------------------------------------------------------------- applying changes


async def test_changes_and_deletions_are_applied_without_duplicates(
    client: AsyncTestClient[Any], cal: SyncCalendar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "google_import_page_size", 2)
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    series = [
        timed(
            f"series1_{(START + n * 7 * DAY).strftime('%Y%m%dT%H%M%SZ')}",
            START + n * 7 * DAY,
            recurringEventId="series1",
        )
        for n in range(3)
    ]
    cal.put(
        timed("keep", START),
        timed("rename", START + timedelta(hours=2)),
        timed("drop", START + timedelta(hours=4)),
        timed("leave_window", START + timedelta(hours=6)),
        *series,
    )
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    await run_jobs()
    before = await google_copies(anna["id"])
    assert len(before) == 7 and (await account_of(anna["id"])).sync_token == f"sync-{cal.seq}"
    full_requests = len(cal.list_requests)

    cal.edit(
        "rename",
        summary="Планёрка перенесена",
        start={"dateTime": iso(START + timedelta(hours=3))},
        end={"dateTime": iso(START + timedelta(hours=4))},
    )
    cal.remove("drop")
    cal.put(timed("new", START + DAY))
    cal.put(timed("far_away", NOW + 200 * DAY))  # created outside the window
    cal.edit(
        "leave_window",
        start={"dateTime": iso(NOW + 150 * DAY)},
        end={"dateTime": iso(NOW + 150 * DAY + timedelta(hours=1))},
    )
    cal.remove("series1")  # the whole recurring series is deleted: Google reports the series id
    cal.put(timed("ours", START, extendedProperties={"private": {"edtech_event_id": str(uuid.uuid4())}}))

    status = await sync_now(client, ah)
    assert status["status"] == "syncing"
    (job,) = [j for j in await jobs() if j.reason == "manual"]
    assert (job.kind, job.status) == ("incremental", "queued")
    assert await run_jobs() == 1
    incremental = cal.list_requests[full_requests:]
    assert all(r["syncToken"] == f"sync-{cal.seq - 7}" for r in incremental if "pageToken" not in r)
    assert len(incremental) == 4  # 7 changes, 2 per page

    after = await google_copies(anna["id"])
    assert set(after) == {"keep", "rename", "new"}
    renamed = after["rename"]
    assert renamed.id == before["rename"].id and renamed.version == 2  # updated in place
    assert renamed.title == "Планёрка перенесена" and renamed.start_at == START + timedelta(hours=3)
    assert after["keep"].version == 1
    account = await account_of(anna["id"])
    assert (account.sync_token, account.sync_state) == (f"sync-{cal.seq}", "idle")
    assert (await client.get(f"{BASE}/status", headers=ah)).json()["status"] == "synced"
    imported = [e.payload for e in await events("calendar.google_imported")]
    assert [p["kind"] for p in imported] == ["full", "incremental"] and "Планёрка" not in str(imported)

    # nothing changed since: an incremental sync leaves every row as it is
    await sync_now(client, ah)
    await run_jobs()
    again = await google_copies(anna["id"])
    assert {k: v.version for k, v in again.items()} == {k: v.version for k, v in after.items()}
    # the owner's calendar shows the new state
    shown = (await client.get("/api/v1/calendar/events", params=window(), headers=ah)).json()["items"]
    assert {e["title"] for e in shown if e["source"] == "google"} == {
        "Событие keep",
        "Планёрка перенесена",
        "Событие new",
    }


# --------------------------------------------------------------------------- recovery


async def test_failures_and_expired_cursor_lose_nothing(
    client: AsyncTestClient[Any], cal: SyncCalendar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "google_import_page_size", 2)
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    cal.put(*(timed(f"e{n}", START + n * timedelta(hours=2)) for n in range(4)))
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    await run_jobs()
    token = (await account_of(anna["id"])).sync_token

    # a failure between two pages: page 1 is applied, the cursor stays, the retry re-applies everything
    cal.edit("e0", summary="Первая правка")
    cal.edit("e1", summary="Вторая правка")
    cal.remove("e2")
    cal.edit("e3", summary="Четвёртая правка")
    cal.fail[len(cal.list_requests) + 2] = httpx.Response(500, text="backend error")
    await sync_now(client, ah)
    await run_jobs()
    account = await account_of(anna["id"])
    assert account.sync_token == token and account.sync_error == "google_unavailable"
    copies = await google_copies(anna["id"])
    assert copies["e0"].title == "Первая правка" and "e2" in copies and copies["e3"].title == "Событие e3"
    await make_due()
    await run_jobs()
    copies = await google_copies(anna["id"])
    assert set(copies) == {"e0", "e1", "e3"} and copies["e3"].title == "Четвёртая правка"
    assert copies["e0"].version == 2  # re-applying the same change did not bump it again
    assert (await account_of(anna["id"])).sync_token == f"sync-{cal.seq}"

    # Google forgot the cursor (410): a full import runs in the same job and repairs the copy
    async with get_sessionmaker()() as session:  # a stale local row Google no longer has
        await session.execute(
            text(
                "INSERT INTO calendar_events (id, organization_id, owner_id, type, status, title, start_at, end_at,"
                " timezone, all_day, is_busy, external_calendar_id, external_event_id, version)"
                " VALUES (:id, :org, :owner, 'external_google', 'confirmed', 'Призрак', now(), now() + interval '1 hour',"
                " 'UTC', false, true, 'primary', 'ghost', 1)"
            ),
            {"id": uuid.uuid4(), "org": uuid.UUID(org.id), "owner": uuid.UUID(anna["id"])},
        )
        await session.commit()
    cal.expire_all_tokens()
    cal.put(timed("after_410", START + DAY))
    requests_before = len(cal.list_requests)
    await sync_now(client, ah)
    assert await run_jobs() == 1
    used = cal.list_requests[requests_before:]
    assert "syncToken" in used[0] and all("timeMin" in r for r in used[1:])
    copies = await google_copies(anna["id"])
    assert "ghost" not in copies and "after_410" in copies and len(copies) == 4
    account = await account_of(anna["id"])
    assert (account.sync_state, account.sync_token) == ("idle", f"sync-{cal.seq}")
    assert (await jobs())[-1].status == "done"

    # a cursor Google cannot read at all comes back as 400, not 410: also repaired by a full import
    async with get_sessionmaker()() as session:
        await session.execute(update(CalendarGoogleAccount).values(sync_token="corrupted-cursor"))
        await session.commit()
    requests_before = len(cal.list_requests)
    await sync_now(client, ah)
    assert await run_jobs() == 1
    used = cal.list_requests[requests_before:]
    assert used[0]["syncToken"] == "corrupted-cursor" and "timeMin" in used[1]
    account = await account_of(anna["id"])
    assert (account.sync_state, account.sync_token, account.sync_error) == ("idle", f"sync-{cal.seq}", None)

    # no cursor at all (Google gave none last time): the requested incremental sync is a full import
    async with get_sessionmaker()() as session:
        await session.execute(update(CalendarGoogleAccount).values(sync_token=None))
        await session.commit()
    requests_before = len(cal.list_requests)
    await sync_now(client, ah)
    await run_jobs()
    assert "timeMin" in cal.list_requests[requests_before]

    # an aged window is re-read in full, so it keeps reaching 90 days ahead
    async with get_sessionmaker()() as session:
        await session.execute(
            update(CalendarGoogleAccount).values(sync_window_start=datetime.now(UTC) - timedelta(days=38))
        )
        await session.commit()
    requests_before = len(cal.list_requests)
    await sync_now(client, ah)
    await run_jobs()
    assert "timeMin" in cal.list_requests[requests_before]
    account = await account_of(anna["id"])
    assert account.sync_window_end is not None
    assert account.sync_window_end > datetime.now(UTC) + timedelta(days=89)


async def test_lost_push_is_caught_by_the_schedule(client: AsyncTestClient[Any], cal: SyncCalendar) -> None:
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")
    carl, ch = await org.employee("carl@example.com")
    cal.put(timed("e0", START))
    for headers, sub in ((ah, "g-anna"), (bh, "g-bob"), (ch, "g-carl")):
        assert (await connect(client, headers, cal, sub=sub)).status_code == 200
    await run_jobs()
    sm, settings = get_sessionmaker(), get_settings()

    # just synced: nothing to do
    assert await google_sync.schedule_syncs(sm, settings) == 0
    # a change in Google and no push about it: after the interval the schedule picks the calendar up
    cal.edit("e0", summary="Изменено без уведомления")
    await age_last_sync(anna["id"], settings.google_sync_interval_seconds + 5)
    await age_last_sync(bob["id"], settings.google_sync_interval_seconds - 60)
    # Carl's connection is lost: he is not scheduled
    async with get_sessionmaker()() as session:
        await session.execute(
            update(CalendarGoogleAccount)
            .where(CalendarGoogleAccount.user_id == uuid.UUID(carl["id"]))
            .values(status="reconnect_required", last_synced_at=datetime.now(UTC) - DAY)
        )
        await session.commit()
    assert await google_sync.schedule_syncs(sm, settings) == 1
    assert [(j.reason, j.kind) for j in await jobs() if j.status == "queued"] == [("schedule", "incremental")]
    assert await google_sync.schedule_syncs(sm, settings) == 0  # already waiting
    await run_jobs()
    assert (await google_copies(anna["id"]))["e0"].title == "Изменено без уведомления"
    assert (await google_copies(bob["id"]))["e0"].title == "Событие e0"  # Bob's turn has not come yet

    # a calendar whose sync failed is retried, but not before the pause
    async with get_sessionmaker()() as session:
        await session.execute(
            update(CalendarGoogleAccount)
            .where(CalendarGoogleAccount.user_id == uuid.UUID(bob["id"]))
            .values(sync_state="error", sync_error="google_unavailable")
        )
        await session.execute(
            update(CalendarGoogleSyncJob)
            .where(CalendarGoogleSyncJob.user_id == uuid.UUID(bob["id"]))
            .values(finished_at=datetime.now(UTC) - timedelta(minutes=10))
        )
        await session.commit()
    assert await google_sync.schedule_syncs(sm, settings) == 0
    async with get_sessionmaker()() as session:
        await session.execute(
            update(CalendarGoogleSyncJob)
            .where(CalendarGoogleSyncJob.user_id == uuid.UUID(bob["id"]))
            .values(
                finished_at=datetime.now(UTC)
                - timedelta(seconds=settings.google_sync_error_retry_seconds + 5)
            )
        )
        await session.commit()
    assert await google_sync.schedule_syncs(sm, settings) == 1
    await run_jobs()
    assert (await account_of(bob["id"])).sync_state == "idle"
    assert (await google_copies(bob["id"]))["e0"].title == "Изменено без уведомления"


# --------------------------------------------------------------------------- ordering and triggers


async def test_jobs_are_ordered_folded_and_triggered_by_opening_the_calendar(
    client: AsyncTestClient[Any], cal: SyncCalendar
) -> None:
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")
    cal.put(timed("e0", START))
    assert (await connect(client, ah, cal, sub="g-anna")).status_code == 200
    await run_jobs()

    # requests while nothing runs fold into one waiting job; a full request upgrades it
    for _ in range(3):
        await sync_now(client, ah)
    waiting = [j for j in await jobs() if j.status == "queued"]
    assert len(waiting) == 1 and waiting[0].kind == "incremental"
    assert (
        await connect(client, ah, cal, sub="g-anna")
    ).status_code == 200  # reconnect asks for a full import
    waiting = [j for j in await jobs() if j.status == "queued"]
    assert len(waiting) == 1 and waiting[0].kind == "full"

    # while one job runs, the next one waits for it and is not started in parallel
    async with get_sessionmaker()() as session:
        await session.execute(
            update(CalendarGoogleSyncJob)
            .where(CalendarGoogleSyncJob.status == "queued")
            .values(status="running", updated_at=datetime.now(UTC))
        )
        await session.commit()
    await sync_now(client, ah)
    assert sorted(j.status for j in await jobs() if j.status in ("queued", "running")) == [
        "queued",
        "running",
    ]
    assert await google_sync.process_next_job(get_sessionmaker(), get_settings()) is False
    # ...unless the running one has gone silent: then it is written off and the waiting one runs
    async with get_sessionmaker()() as session:
        await session.execute(
            update(CalendarGoogleSyncJob)
            .where(CalendarGoogleSyncJob.status == "running")
            .values(updated_at=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()
    assert await run_jobs() >= 1
    statuses = sorted(j.status for j in await jobs())
    assert "queued" not in statuses and "running" not in statuses

    # opening one's own calendar asks for a sync when the copy is old - once, without waiting for Google
    requests_before = len(cal.list_requests)
    params = {"start": iso(NOW), "end": iso(NOW + DAY)}
    shown = await client.get("/api/v1/calendar/events", params=params, headers=ah)
    assert shown.json()["sync"]["google"]["status"] == "synced"  # fresh: nothing queued
    assert not [j for j in await jobs() if j.status == "queued"]
    await age_last_sync(anna["id"], get_settings().google_sync_on_view_seconds + 5)
    shown = await client.get("/api/v1/calendar/events", params=params, headers=ah)
    assert shown.json()["sync"]["google"]["status"] == "syncing"
    await client.get("/api/v1/calendar/events", params=params, headers=ah)
    view_jobs = [j for j in await jobs() if j.reason == "view"]
    assert len(view_jobs) == 1 and len(cal.list_requests) == requests_before
    # looking at a colleague's calendar does not start anything for them
    await run_jobs()
    await age_last_sync(anna["id"], get_settings().google_sync_on_view_seconds + 5)
    await client.get("/api/v1/calendar/events", params={**params, "user_id": anna["id"]}, headers=bh)
    assert not [j for j in await jobs() if j.status == "queued"]

    # the refresh button: errors for those without a working connection
    assert (await client.post(f"{BASE}/sync", headers=bh)).json()["code"] == "GOOGLE_NOT_CONNECTED"
    async with get_sessionmaker()() as session:
        await session.execute(update(CalendarGoogleAccount).values(status="reconnect_required"))
        await session.commit()
    assert (await client.post(f"{BASE}/sync", headers=ah)).json()["code"] == "GOOGLE_RECONNECT_REQUIRED"
    assert (await client.post(f"{BASE}/sync")).status_code == 401

    # disconnecting removes the waiting jobs with the account
    await client.delete(f"{BASE}/disconnect", headers=ah)
    async with get_sessionmaker()() as session:
        assert (
            await session.scalars(select(CalendarEvent).where(CalendarEvent.type == "external_google"))
        ).all() == []
        assert (await session.scalars(select(CalendarGoogleSyncJob))).all() == []
