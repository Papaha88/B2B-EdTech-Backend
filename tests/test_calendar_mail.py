"""Corporate calendar: answers to invitations (task 19), invitation / update / cancellation letters with
an .ics file (20) and reminders before a meeting (21)."""

import uuid
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import select, text, update

from app.config import get_settings
from app.db.models import CalendarEvent, EmailTask
from app.db.session import get_sessionmaker
from app.domains.calendar import google_sync, mail
from app.domains.notifications.email import build_message
from app.workers.loops import deliver_pending_emails
from tests.conftest import events
from tests.test_calendar import add_event, assign
from tests.test_calendar_meetings import EVENTS, TITLE, meeting, team

FREE_BUSY = "/api/v1/calendar/free-busy"


async def letters(*templates: str) -> list[EmailTask]:
    async with get_sessionmaker()() as session:
        stmt = (
            select(EmailTask)
            .where(EmailTask.template.startswith("calendar_"))
            .order_by(EmailTask.created_at, EmailTask.recipient_email)
        )
        if templates:
            stmt = stmt.where(EmailTask.template.in_(templates))
        return list(await session.scalars(stmt))


def ics_of(task: EmailTask) -> tuple[EmailMessage, str, dict[str, list[tuple[dict[str, str], str]]]]:
    """The built message, the raw .ics and its properties (unfolded) by name."""
    message = build_message(task)
    parts = list(message.walk())
    alternative = next(p for p in parts if p.get_content_type() == "text/calendar")
    attachment = next(p for p in parts if p.get_content_type() == "application/ics")
    raw = attachment.get_payload(decode=True).decode("utf-8")
    assert alternative.get_content().replace("\r\n", "\n") == raw.replace("\r\n", "\n")
    assert alternative.get_param("method") == task.payload["calendar"]["method"]
    assert raw.endswith("\r\n") and "\n" not in raw.replace("\r\n", "")
    for line in raw.split("\r\n"):
        assert len(line.encode("utf-8")) <= 75, line
    props: dict[str, list[tuple[dict[str, str], str]]] = {}
    for line in raw.replace("\r\n ", "").split("\r\n"):
        if not line:
            continue
        head, value = (
            line.split(":", 1) if not line.startswith(("ORGANIZER", "ATTENDEE")) else _split_address(line)
        )
        name, *params = head.split(";")
        props.setdefault(name, []).append((dict(p.split("=", 1) for p in params), value))
    return message, raw, props


def _split_address(line: str) -> tuple[str, str]:
    index = line.index(":mailto:")
    return line[:index], line[index + 1 :]


def one(props: dict[str, list[tuple[dict[str, str], str]]], name: str) -> str:
    (value,) = [v for _, v in props[name]]
    return value


def attendees(props: dict[str, list[tuple[dict[str, str], str]]]) -> dict[str, str]:
    return {value.removeprefix("mailto:"): params["PARTSTAT"] for params, value in props.get("ATTENDEE", [])}


class Outbox:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self.fail_next = 0

    async def __call__(self, message: EmailMessage) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("smtp down")
        self.sent.append(message)


async def deliver(outbox: Outbox) -> int:
    return await deliver_pending_emails(get_sessionmaker(), get_settings(), outbox)


# --------------------------------------------------------------------------- 19: RSVP


async def test_only_the_invited_answer_and_only_for_themselves(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    other_org_admin = (
        await client.post(
            "/api/v1/auth/register",
            json={
                "organization_name": "Globex Inc",
                "admin_email": "boss@globex.example",
                "admin_password": "Secret123",
                "admin_first_name": "Eve",
                "admin_last_name": "Boss",
            },
        )
    ).json()
    eve_h = {"Authorization": f"Bearer {other_org_admin['access_token']}"}
    created = await client.post(
        EVENTS, json=meeting(attendee_ids=[t.ids["bob"], t.ids["carl"]]), headers=t.h["anna"]
    )
    event_id = created.json()["id"]
    url = f"{EVENTS}/{event_id}/rsvp"

    async def answer(headers: dict[str, str], status: str) -> Any:
        return await client.post(url, json={"status": status}, headers=headers)

    resp = await answer(t.h["bob"], "accepted")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["my_rsvp"] == "accepted" and body["version"] == 1  # the meeting itself did not change
    bob = next(a for a in body["attendees"] if a["user_id"] == t.ids["bob"])
    assert bob["rsvp_status"] == "accepted" and bob["responded_at"] is not None
    assert (
        next(a for a in body["attendees"] if a["user_id"] == t.ids["carl"])["rsvp_status"] == "needs_action"
    )
    changed = await events("calendar.rsvp_changed")
    assert (
        len(changed) == 1
        and changed[0].payload["rsvp_status"] == "accepted"
        and TITLE not in str(changed[0].payload)
    )

    # the same answer again changes nothing; another answer replaces it
    assert (await answer(t.h["bob"], "accepted")).status_code == 200 and len(
        await events("calendar.rsvp_changed")
    ) == 1
    assert (await answer(t.h["bob"], "tentative")).json()["my_rsvp"] == "tentative"
    assert (await answer(t.h["bob"], "declined")).json()["my_rsvp"] == "declined"
    assert [e.payload["previous"] for e in await events("calendar.rsvp_changed")] == [
        "needs_action",
        "accepted",
        "tentative",
    ]
    # a declined meeting does not occupy Bob's time
    fb = await client.post(
        FREE_BUSY,
        json={
            "user_ids": [t.ids["bob"]],
            "start_at": "2026-10-25T00:00:00Z",
            "end_at": "2026-10-26T00:00:00Z",
        },
        headers=t.h["carl"],
    )
    assert fb.json()["calendars"][0]["busy"] == []

    # the organizer has nothing to answer; who is not invited does not even see the meeting
    assert (await answer(t.h["anna"], "accepted")).json()["code"] == "NOT_AN_ATTENDEE"
    for headers in (t.h["dora"], t.h["admin"], eve_h):
        assert (await answer(headers, "accepted")).status_code == 404
    assert (await client.post(url, json={"status": "maybe"}, headers=t.h["carl"])).status_code in (400, 422)
    assert (await client.post(url, json={"status": "accepted"})).status_code == 401
    assert (
        await client.post(f"{EVENTS}/{uuid.uuid4()}/rsvp", json={"status": "accepted"}, headers=t.h["bob"])
    ).status_code == 404
    shown = (await client.get(f"{EVENTS}/{event_id}", headers=t.h["anna"])).json()
    assert shown["version"] == 1 and len(shown["attendees"]) == 2

    # a study slot is nobody's invitation
    _, assignment_id = await assign(t.org, t.ids["anna"])
    slot = await add_event(t.org.id, t.ids["anna"], type="study_slot", assignment_id=uuid.UUID(assignment_id))
    resp = await client.post(f"{EVENTS}/{slot}/rsvp", json={"status": "accepted"}, headers=t.h["anna"])
    assert resp.json()["code"] == "NOT_AN_ATTENDEE"

    # a cancelled meeting takes no answers
    assert (await client.delete(f"{EVENTS}/{event_id}", headers=t.h["anna"])).status_code == 204
    assert (await answer(t.h["carl"], "accepted")).json()["code"] == "EVENT_CANCELLED"


# --------------------------------------------------------------------------- 20: letters with .ics


async def test_invitation_update_and_cancellation_letters(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    anna, bob, carl, dora = (t.ids[n] for n in ("anna", "bob", "carl", "dora"))
    description = "Повестка: ошибки, вопросы; итоги.\nВторая строка с длинным текстом " + "очень " * 20
    body = meeting(
        attendee_ids=[bob, carl],
        description=description,
        custom_meeting_url="https://telemost.example/j/123",
        idempotency_key="form-1",
    )
    created = await client.post(EVENTS, json=body, headers=t.h["anna"])
    event_id = created.json()["id"]
    assert (await client.post(EVENTS, json=body, headers=t.h["anna"])).status_code == 200  # a repeated form

    invites = sorted(await letters(), key=lambda x: x.recipient_email)
    assert [(x.template, x.recipient_email) for x in invites] == [
        ("calendar_invite", "bob@example.com"),
        ("calendar_invite", "carl@example.com"),
    ]  # once each, nothing to the organizer
    message, raw, props = ics_of(invites[0])
    assert message["Subject"] == f"Приглашение: {TITLE} — 25 октября 2026, 14:00–14:30 (Europe/Moscow)"
    assert message["To"] == "bob@example.com"
    text_part = message.get_body(("plain",)).get_content()
    assert "Анна Иванова приглашает вас" in text_part and "https://telemost.example/j/123" in text_part
    assert f"/calendar?event={event_id}" in text_part
    assert one(props, "METHOD") == "REQUEST" and one(props, "STATUS") == "CONFIRMED"
    uid = f"{event_id}@edtech.local"
    assert one(props, "UID") == uid and one(props, "SEQUENCE") == "0"
    assert (one(props, "DTSTART"), one(props, "DTEND")) == ("20261025T110000Z", "20261025T113000Z")
    assert one(props, "SUMMARY") == TITLE
    assert one(props, "DESCRIPTION").startswith("Повестка: ошибки\\, вопросы\\; итоги.\\nВторая строка")
    assert one(props, "LOCATION") == "https://telemost.example/j/123"
    assert props["ORGANIZER"][0] == ({"CN": '"Анна Иванова"'}, "mailto:anna@example.com")
    assert attendees(props) == {"bob@example.com": "NEEDS-ACTION", "carl@example.com": "NEEDS-ACTION"}
    assert "\r\n " in raw  # long lines were folded

    # an answer is not a reason to write to anybody
    await client.post(f"{EVENTS}/{event_id}/rsvp", json={"status": "accepted"}, headers=t.h["bob"])
    assert len(await letters()) == 2

    async def change(version: int, **fields: Any) -> None:
        resp = await client.patch(
            f"{EVENTS}/{event_id}", json={"version": version, **fields}, headers=t.h["anna"]
        )
        assert resp.status_code == 200, resp.text

    # the title changes: everybody gets an update of the same entry, with a higher SEQUENCE
    await change(1, title="Разбор урока")
    updates = sorted(await letters("calendar_update"), key=lambda x: x.recipient_email)
    assert [x.recipient_email for x in updates] == ["bob@example.com", "carl@example.com"]
    _, _, props = ics_of(updates[0])
    assert (one(props, "UID"), one(props, "SEQUENCE"), one(props, "SUMMARY")) == (uid, "1", "Разбор урока")
    assert attendees(props) == {"bob@example.com": "ACCEPTED", "carl@example.com": "NEEDS-ACTION"}

    # Carl is taken off, Dora added: Carl gets a cancellation, Dora an invitation, Bob nothing
    await change(2, attendee_ids=[bob, dora])
    latest = (await letters())[4:]
    assert sorted((x.template, x.recipient_email) for x in latest) == [
        ("calendar_cancel", "carl@example.com"),
        ("calendar_invite", "dora@example.com"),
    ]
    carl_letter = next(x for x in latest if x.recipient_email == "carl@example.com")
    message, _, props = ics_of(carl_letter)
    assert one(props, "METHOD") == "CANCEL" and one(props, "STATUS") == "CANCELLED"
    assert (one(props, "UID"), one(props, "SEQUENCE")) == (uid, "2") and attendees(props) == {
        "carl@example.com": "NEEDS-ACTION"
    }
    assert message["Subject"].startswith("Встреча отменена: Разбор урока")
    _, _, props = ics_of(next(x for x in latest if x.recipient_email == "dora@example.com"))
    assert set(attendees(props)) == {"bob@example.com", "dora@example.com"}

    # a move: new times, answers asked again
    await change(3, start_at="2026-10-26T10:00:00+03:00", end_at="2026-10-26T11:00:00+03:00")
    moved = (await letters())[6:]
    assert sorted((x.template, x.recipient_email) for x in moved) == [
        ("calendar_update", "bob@example.com"),
        ("calendar_update", "dora@example.com"),
    ]
    message, _, props = ics_of(next(x for x in moved if x.recipient_email == "bob@example.com"))
    assert (one(props, "SEQUENCE"), one(props, "DTSTART")) == ("3", "20261026T070000Z")
    assert set(attendees(props).values()) == {"NEEDS-ACTION"}
    assert "26 октября 2026, 10:00–11:00 (Europe/Moscow)" in message["Subject"]

    # cancellation: to everybody still invited, once
    assert (await client.delete(f"{EVENTS}/{event_id}", headers=t.h["anna"])).status_code == 204
    assert (await client.delete(f"{EVENTS}/{event_id}", headers=t.h["anna"])).status_code == 204
    cancelled = (await letters())[8:]
    assert sorted((x.template, x.recipient_email) for x in cancelled) == [
        ("calendar_cancel", "bob@example.com"),
        ("calendar_cancel", "dora@example.com"),
    ]
    _, _, props = ics_of(cancelled[0])
    assert (one(props, "METHOD"), one(props, "STATUS"), one(props, "SEQUENCE")) == (
        "CANCEL",
        "CANCELLED",
        "4",
    )
    assert {one(ics_of(x)[2], "UID") for x in await letters()} == {uid}

    # the same work done twice does not write twice
    async with get_sessionmaker()() as session:
        event = await session.get(CalendarEvent, uuid.UUID(event_id))
        assert event is not None
        assert await mail.on_meeting_change(session, event, change="cancelled") == 0
        await session.commit()
    assert len(await letters()) == 10
    # nothing for study slots, and the letters carry the meeting text only to the invited
    outbox_payloads = str([e.payload for e in await events("notification.requested")])
    assert TITLE not in outbox_payloads and "Повестка" not in outbox_payloads


async def test_letters_survive_smtp_failures_and_skip_blocked_people(client: AsyncTestClient[Any]) -> None:
    t = await team(client)
    blocked = t.ids["emil"]
    await client.patch(f"/api/v1/employees/{blocked}", json={"status": "blocked"}, headers=t.org.h)
    async with get_sessionmaker()() as session:  # a blocked colleague stays on an old meeting
        await session.execute(text("UPDATE email_tasks SET status = 'sent'"))
        await session.commit()
    resp = await client.post(EVENTS, json=meeting(attendee_ids=[t.ids["bob"]]), headers=t.h["anna"])
    event_id = resp.json()["id"]
    async with get_sessionmaker()() as session:
        await session.execute(
            text(
                "INSERT INTO calendar_event_attendees (id, organization_id, event_id, user_id, rsvp_status)"
                " VALUES (:id, :org, :event, :user, 'needs_action')"
            ),
            {
                "id": uuid.uuid4(),
                "org": uuid.UUID(t.org.id),
                "event": uuid.UUID(event_id),
                "user": uuid.UUID(blocked),
            },
        )
        await session.commit()
    await client.patch(
        f"{EVENTS}/{event_id}", json={"version": 1, "title": "Новое название"}, headers=t.h["anna"]
    )
    assert [x.recipient_email for x in await letters("calendar_update")] == ["bob@example.com"]

    outbox = Outbox()
    outbox.fail_next = 1
    assert await deliver(outbox) == 2
    pending = [x for x in await letters() if x.status == "pending"]
    assert len(pending) == 1 and pending[0].attempts == 1 and outbox.sent  # one went, one waits for a retry
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EmailTask).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
    assert await deliver(outbox) == 1
    assert {x.status for x in await letters()} == {"sent"} and len(outbox.sent) == 2
    assert await deliver(outbox) == 0  # nothing is sent twice


# --------------------------------------------------------------------------- 21: reminders


async def test_reminder_is_sent_once_and_never_stale(
    client: AsyncTestClient[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    t = await team(client)
    sm, settings = get_sessionmaker(), get_settings()
    soon = (datetime.now(UTC) + timedelta(minutes=10)).replace(second=0, microsecond=0)

    async def create(start: datetime, *people: str, title: str = "Созвон") -> str:
        resp = await client.post(
            EVENTS,
            json=meeting(
                title=title,
                start_at=start.isoformat(),
                end_at=(start + timedelta(minutes=30)).isoformat(),
                attendee_ids=[t.ids[p] for p in people],
                custom_meeting_url="https://telemost.example/j/1",
            ),
            headers=t.h["anna"],
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    main = await create(soon, "bob", "carl", "dora", title="Ежедневный созвон")
    await client.post(f"{EVENTS}/{main}/rsvp", json={"status": "accepted"}, headers=t.h["bob"])
    await client.post(f"{EVENTS}/{main}/rsvp", json={"status": "declined"}, headers=t.h["carl"])
    await create(soon + timedelta(minutes=40), "bob")  # too early for a reminder
    await create(datetime.now(UTC) - timedelta(minutes=5), "bob")  # already started

    assert await mail.schedule_reminders(sm, settings) == 3
    assert await mail.schedule_reminders(sm, settings) == 0  # once
    reminders = await letters("calendar_reminder")
    assert sorted(x.recipient_email for x in reminders) == [
        "anna@example.com",
        "bob@example.com",
        "dora@example.com",
    ]
    message = build_message(reminders[0])
    local = soon.astimezone(ZoneInfo("Europe/Moscow"))
    assert message["Subject"] == f"Напоминание: «Ежедневный созвон» в {local:%H:%M}"
    body = message.get_body(("plain",)).get_content()
    assert "https://telemost.example/j/1" in body and "Europe/Moscow" in body
    assert not [p for p in message.walk() if p.get_content_type() == "text/calendar"]

    # Dora declines before the letter goes out: hers is dropped, the others go
    await client.post(f"{EVENTS}/{main}/rsvp", json={"status": "declined"}, headers=t.h["dora"])
    outbox = Outbox()
    await deliver(outbox)
    reminders_sent = [m["To"] for m in outbox.sent if m["Subject"].startswith("Напоминание")]
    assert sorted(reminders_sent) == ["anna@example.com", "bob@example.com"]
    dropped = [x for x in await letters("calendar_reminder") if x.status == "suppressed"]
    assert [(x.recipient_email, x.last_error) for x in dropped] == [("dora@example.com", "stale")]

    # moved after the reminder was queued: the old one is dropped, the new time gets its own
    moving = await create(soon + timedelta(minutes=2), "bob", title="Переносимая встреча")
    assert await mail.schedule_reminders(sm, settings) == 2
    await client.patch(
        f"{EVENTS}/{moving}",
        json={
            "version": 1,
            "start_at": (soon + timedelta(days=1)).isoformat(),
            "end_at": (soon + timedelta(days=1, minutes=30)).isoformat(),
        },
        headers=t.h["anna"],
    )
    outbox = Outbox()
    await deliver(outbox)
    assert not [
        m for m in outbox.sent if "Переносимая" in m["Subject"] and m["Subject"].startswith("Напоминание")
    ]
    await client.patch(
        f"{EVENTS}/{moving}",
        json={
            "version": 2,
            "start_at": (soon + timedelta(minutes=3)).isoformat(),
            "end_at": (soon + timedelta(minutes=33)).isoformat(),
        },
        headers=t.h["anna"],
    )
    assert await mail.schedule_reminders(sm, settings) == 2  # a new start time, a new reminder
    # cancelled after the reminder was queued: nothing goes out
    await client.delete(f"{EVENTS}/{moving}", headers=t.h["anna"])
    outbox = Outbox()
    await deliver(outbox)
    assert not [m for m in outbox.sent if m["Subject"].startswith("Напоминание")]
    async with get_sessionmaker()() as session:
        statuses = list(
            await session.scalars(
                select(EmailTask.status).where(
                    EmailTask.template == "calendar_reminder", EmailTask.dedup_key.contains(moving)
                )
            )
        )
    assert sorted(s.value for s in statuses) == ["suppressed"] * 4

    # reminders can be switched off
    monkeypatch.setattr(settings, "calendar_reminder_minutes", 0)
    await create(soon + timedelta(minutes=1), "bob", title="Без напоминания")
    assert await mail.schedule_reminders(sm, settings) == 0


def test_own_invitations_added_by_gmail_are_not_imported() -> None:
    event_id = uuid.uuid4()
    item = {
        "id": "abc123",
        "iCalUID": f"{event_id}@edtech.local",
        "summary": "Разбор урока",
        "start": {"dateTime": "2026-10-26T10:00:00+03:00"},
        "end": {"dateTime": "2026-10-26T11:00:00+03:00"},
    }
    assert google_sync.parse_event(item, "Europe/Moscow") == "remove"
    foreign = {**item, "iCalUID": "abc123@google.com"}
    assert isinstance(google_sync.parse_event(foreign, "Europe/Moscow"), google_sync.ImportedEvent)
    assert mail.uid(event_id) == f"{event_id}@edtech.local"
    assert (
        mail.when(
            datetime(2026, 10, 25, 21, 30, tzinfo=UTC),
            datetime(2026, 10, 25, 22, 30, tzinfo=UTC),
            "Europe/Moscow",
        )
        == "26 октября 2026, 00:30–01:30 (Europe/Moscow)"
    )
    assert (
        mail.when(
            datetime(2026, 10, 25, 20, 0, tzinfo=UTC),
            datetime(2026, 10, 25, 22, 0, tzinfo=UTC),
            "Europe/Moscow",
        )
        == "25 октября 2026, 23:00 – 26 октября 2026, 01:00 (Europe/Moscow)"
    )
