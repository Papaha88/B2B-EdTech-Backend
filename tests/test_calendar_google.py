"""Corporate calendar: connecting a Google account (task 12), tokens and disconnecting (13).

Google is replaced with an httpx.MockTransport that behaves like its OAuth endpoints: codes are
single use, PKCE is checked, refresh tokens can be revoked, the revoke endpoint records what it got.
"""

import asyncio
import base64
import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from litestar.testing import AsyncTestClient
from sqlalchemy import func, select, text

from app.config import get_settings
from app.core import secrets
from app.db.models import AuditRecord, CalendarEvent, CalendarGoogleAccount, CalendarOAuthState
from app.db.session import get_sessionmaker
from app.domains.calendar import google, google_accounts
from tests.conftest import events, register
from tests.test_calendar import add_event, at, me

BASE = "/api/v1/calendar/google"
FULL_SCOPE = f"openid https://www.googleapis.com/auth/userinfo.email {google.CALENDAR_SCOPE}"


def b64(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


class FakeGoogle:
    def __init__(self) -> None:
        self.codes: dict[str, dict[str, Any]] = {}
        self.refresh_tokens: dict[str, dict[str, Any]] = {}
        self.issued: list[str] = []  # every token and code handed out, to look for leaks
        self.revoked: list[str] = []
        self.revoke_urls: list[str] = []
        self.token_calls = 0
        self.refresh_calls = 0
        self.refresh_failure: str | None = None  # "invalid_grant" | "503"
        self.rotate_refresh = False
        self.revoke_failure = False
        self.counter = 0

    def _next(self, prefix: str) -> str:
        self.counter += 1
        value = f"{prefix}-{self.counter}-{uuid.uuid4().hex}"
        self.issued.append(value)
        return value

    def grant(
        self,
        auth_url: str,
        *,
        sub: str,
        email: str = "anna.personal@gmail.com",
        scope: str = FULL_SCOPE,
        refresh: bool = True,
        aud: str | None = None,
    ) -> tuple[str, str]:
        """What Google does when the user approves: returns (state, code) for the redirect page."""
        query = {k: v[0] for k, v in parse_qs(urlparse(auth_url).query).items()}
        code = self._next("4/code")
        self.codes[code] = {
            "sub": sub,
            "email": email,
            "scope": scope,
            "refresh": refresh,
            "aud": aud or get_settings().google_client_id,
            "challenge": query["code_challenge"],
            "redirect_uri": query["redirect_uri"],
            "used": False,
        }
        return query["state"], code

    def revoke_user(self, sub: str) -> None:
        """The user removed the app in their Google account."""
        for token in self.refresh_tokens.values():
            if token["sub"] == sub:
                token["revoked"] = True

    def _tokens(self, sub: str, email: str, scope: str, aud: str, *, with_refresh: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "access_token": self._next("ya29.access"),
            "expires_in": 3599,
            "scope": scope,
            "token_type": "Bearer",
            "id_token": ".".join(
                [
                    b64({"alg": "RS256", "kid": "test"}),
                    b64(
                        {
                            "iss": "https://accounts.google.com",
                            "aud": aud,
                            "sub": sub,
                            "email": email,
                            "email_verified": True,
                            "exp": int(time.time()) + 3600,
                        }
                    ),
                    "signature",
                ]
            ),
        }
        if with_refresh:
            token = self._next("1//refresh")
            self.refresh_tokens[token] = {"sub": sub, "email": email, "scope": scope, "revoked": False}
            body["refresh_token"] = token
        return body

    async def handler(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if request.url.path == "/revoke":
            self.revoke_urls.append(str(request.url))
            if self.revoke_failure:
                raise httpx.ConnectError("google is down")
            token = form.get("token", "")
            self.revoked.append(token)
            if token in self.refresh_tokens:
                self.refresh_tokens[token]["revoked"] = True
            return httpx.Response(200, json={})
        assert request.url.path == "/token", request.url
        settings = get_settings()
        if (form.get("client_id"), form.get("client_secret")) != (
            settings.google_client_id,
            settings.google_client_secret.get_secret_value(),
        ):
            return httpx.Response(401, json={"error": "invalid_client"})
        self.token_calls += 1
        if form["grant_type"] == "authorization_code":
            grant = self.codes.get(form.get("code", ""))
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            if (
                grant is None
                or grant["used"]
                or grant["challenge"] != challenge
                or grant["redirect_uri"] != form.get("redirect_uri")
            ):
                return httpx.Response(
                    400, json={"error": "invalid_grant", "error_description": "Bad Request"}
                )
            grant["used"] = True
            body = self._tokens(
                grant["sub"], grant["email"], grant["scope"], grant["aud"], with_refresh=grant["refresh"]
            )
            return httpx.Response(200, json=body)
        assert form["grant_type"] == "refresh_token"
        self.refresh_calls += 1
        await asyncio.sleep(0.05)  # long enough for concurrent callers to pile up
        if self.refresh_failure == "503":
            return httpx.Response(503, text="Service Unavailable")
        known = self.refresh_tokens.get(form.get("refresh_token", ""))
        if self.refresh_failure == "invalid_grant" or known is None or known["revoked"]:
            return httpx.Response(
                400, json={"error": "invalid_grant", "error_description": "Token has been revoked."}
            )
        body = self._tokens(
            known["sub"],
            known["email"],
            known["scope"],
            get_settings().google_client_id,
            with_refresh=self.rotate_refresh,
        )
        return httpx.Response(200, json=body)


@pytest.fixture
async def fake() -> AsyncIterator[FakeGoogle]:
    fake_google = FakeGoogle()
    google.set_transport(httpx.MockTransport(fake_google.handler))
    yield fake_google
    google.set_transport(None)


async def connect(
    client: AsyncTestClient[Any], headers: dict[str, str], fake: FakeGoogle, **grant: Any
) -> httpx.Response:
    started = await client.get(f"{BASE}/auth-url", headers=headers)
    assert started.status_code == 200, started.text
    state, code = fake.grant(started.json()["auth_url"], **grant)
    return await client.post(f"{BASE}/callback", json={"state": state, "code": code}, headers=headers)


async def account_of(user_id: str) -> CalendarGoogleAccount | None:
    async with get_sessionmaker()() as session:
        return await session.scalar(
            select(CalendarGoogleAccount).where(CalendarGoogleAccount.user_id == uuid.UUID(user_id))
        )


async def token(user_id: str) -> str:
    return await google_accounts.access_token(get_sessionmaker(), get_settings(), uuid.UUID(user_id))


async def expire_access(user_id: str) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            text("UPDATE calendar_google_accounts SET access_token_expires_at = now() WHERE user_id = :u"),
            {"u": uuid.UUID(user_id)},
        )
        await session.commit()


def code_of(resp: httpx.Response) -> tuple[int, str]:
    return resp.status_code, resp.json().get("code", "")


# --------------------------------------------------------------------------- 12: connecting


async def test_connect_and_keep_every_secret_on_the_server(
    client: AsyncTestClient[Any], fake: FakeGoogle, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")
    texts: list[str] = []

    status = await client.get(f"{BASE}/status", headers=ah)
    assert status.json() == {
        "connected": False,
        "status": "not_connected",
        "google_email": None,
        "scopes": [],
        "connected_at": None,
        "last_synced_at": None,
        "window_start": None,
        "window_end": None,
        "calendar_timezone": None,
        "sync_error": None,
    }

    started = await client.get(f"{BASE}/auth-url", headers=ah)
    texts.append(started.text)
    body = started.json()
    url = urlparse(body["auth_url"])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert (url.scheme, url.netloc, url.path) == ("https", "accounts.google.com", "/o/oauth2/v2/auth")
    assert query["client_id"] == "test-client.apps.googleusercontent.com"
    assert query["redirect_uri"] == "http://localhost:8000/calendar/google/callback"
    assert (
        query["response_type"] == "code"
        and query["access_type"] == "offline"
        and query["prompt"] == "consent"
    )
    assert set(query["scope"].split()) == {"openid", "email", google.CALENDAR_SCOPE}
    assert query["code_challenge_method"] == "S256" and len(query["code_challenge"]) == 43
    assert query["state"] == body["state"] and "client_secret" not in query
    async with get_sessionmaker()() as session:
        stored_state = await session.scalar(select(CalendarOAuthState))
    assert stored_state is not None and body["state"] not in stored_state.state_hash  # only a hash is kept

    state, code = fake.grant(body["auth_url"], sub="g-anna", email="anna.personal@gmail.com")
    resp = await client.post(f"{BASE}/callback", json={"state": state, "code": code}, headers=ah)
    texts.append(resp.text)
    assert resp.status_code == 200, resp.text
    connected = resp.json()
    # connected, the import is queued (the worker is not running in tests)
    assert connected["connected"] is True and connected["status"] == "syncing"
    assert connected["google_email"] == "anna.personal@gmail.com"
    assert google.CALENDAR_SCOPE in connected["scopes"] and connected["last_synced_at"] is None
    status = await client.get(f"{BASE}/status", headers=ah)
    texts.append(status.text)
    assert status.json() == connected

    # the calendar now says it is connected; a colleague sees the state, not the Google address
    own = await client.get(
        "/api/v1/calendar/events", params={"start": at(26).isoformat(), "end": at(27).isoformat()}, headers=ah
    )
    assert own.json()["sync"] == {
        "google": {
            "connected": True,
            "status": "syncing",
            "last_synced_at": None,
            "window_start": None,
            "window_end": None,
        }
    }
    seen = await client.get(
        "/api/v1/calendar/events",
        params={"start": at(26).isoformat(), "end": at(27).isoformat(), "user_id": anna["id"]},
        headers=bh,
    )
    assert seen.json()["sync"]["google"]["status"] == "syncing" and "gmail" not in seen.text
    free_busy = await client.post(
        "/api/v1/calendar/free-busy",
        json={
            "user_ids": [anna["id"], bob["id"]],
            "start_at": at(26).isoformat(),
            "end_at": at(27).isoformat(),
        },
        headers=bh,
    )
    # connected, nothing imported yet: Google's part of the time is unknown, not free
    assert [(c["external_calendar"], c["external_synced_at"]) for c in free_busy.json()["calendars"]] == [
        ("stale", None),
        ("not_connected", None),
    ]
    texts += [own.text, seen.text, free_busy.text]

    # tokens are stored encrypted and bound to their owner
    account = await account_of(anna["id"])
    assert account is not None and account.status == "active" and account.google_subject == "g-anna"
    access, refresh = fake.issued[-2], fake.issued[-1]
    assert account.access_token_encrypted and account.refresh_token_encrypted
    assert access not in account.access_token_encrypted and refresh not in account.refresh_token_encrypted
    assert (
        secrets.decrypt(
            account.refresh_token_encrypted, owner=f"google-refresh:{anna['id']}", purpose="google"
        )
        == refresh
    )
    for owner, purpose in ((f"google-refresh:{bob['id']}", "google"), (f"google-refresh:{anna['id']}", "ai")):
        assert secrets.decrypt(account.refresh_token_encrypted, owner=owner, purpose=purpose) is None

    connected_events = await events("calendar.google_connected")
    assert len(connected_events) == 1
    assert set(connected_events[0].payload) == {"user_id", "account_id", "reconnected"}

    # nothing secret anywhere outside the encrypted columns: responses, logs, outbox, audit
    async with get_sessionmaker()() as session:
        audit = [json.dumps([a.changes, a.meta]) for a in await session.scalars(select(AuditRecord))]
    everything = "\n".join([*texts, caplog.text, *audit, *(json.dumps(e.payload) for e in await events())])
    for secret in [
        *fake.issued,
        get_settings().google_client_secret.get_secret_value(),
        "anna.personal@gmail.com",
    ]:
        if secret == "anna.personal@gmail.com":
            assert secret not in caplog.text and all(secret not in a for a in audit)
            continue
        assert secret not in everything, secret[:12]
    assert "4/code" not in caplog.text


async def test_state_is_single_use_and_belongs_to_its_user(
    client: AsyncTestClient[Any], fake: FakeGoogle
) -> None:
    org = await register(client)
    other = await register(client, "Globex Inc")
    _, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")
    _, eh = await other.employee("eve@example.com")

    async def callback(headers: dict[str, str], **body: Any) -> httpx.Response:
        return await client.post(f"{BASE}/callback", json=body, headers=headers)

    started = (await client.get(f"{BASE}/auth-url", headers=ah)).json()
    state, code = fake.grant(started["auth_url"], sub="g-anna")
    # somebody else - a colleague or another company - cannot finish Anna's attempt
    for headers in (bh, eh):
        assert code_of(await callback(headers, state=state, code=code)) == (400, "OAUTH_STATE_INVALID")
    assert fake.token_calls == 0 and await account_of(bob["id"]) is None
    # ...and their attempts did not spend it
    assert (await callback(ah, state=state, code=code)).status_code == 200
    # the same callback again: the state is used, Google is not even asked
    assert code_of(await callback(ah, state=state, code=code)) == (400, "OAUTH_STATE_INVALID")
    assert fake.token_calls == 1
    assert code_of(await callback(ah, state="made-up", code=code)) == (400, "OAUTH_STATE_INVALID")

    # a fresh state with a code that was already exchanged: Google refuses, nothing changes
    fresh = (await client.get(f"{BASE}/auth-url", headers=ah)).json()
    assert code_of(await callback(ah, state=fresh["state"], code=code)) == (400, "GOOGLE_CODE_INVALID")

    # expired
    late = (await client.get(f"{BASE}/auth-url", headers=bh)).json()
    late_state, late_code = fake.grant(late["auth_url"], sub="g-bob")
    async with get_sessionmaker()() as session:
        await session.execute(
            text("UPDATE calendar_oauth_states SET expires_at = now() - interval '1 second'")
        )
        await session.commit()
    assert code_of(await callback(bh, state=late_state, code=late_code)) == (400, "OAUTH_STATE_INVALID")

    # the user said "no" on Google's screen
    denied = (await client.get(f"{BASE}/auth-url", headers=bh)).json()
    assert code_of(await callback(bh, state=denied["state"], error="access_denied")) == (
        400,
        "GOOGLE_ACCESS_DENIED",
    )
    assert code_of(await callback(bh, state=denied["state"], error="access_denied")) == (
        400,
        "OAUTH_STATE_INVALID",
    )
    assert (await client.get(f"{BASE}/status", headers=bh)).json()["status"] == "not_connected"
    other_error = (await client.get(f"{BASE}/auth-url", headers=bh)).json()
    assert code_of(await callback(bh, state=other_error["state"], error="server_error")) == (
        400,
        "GOOGLE_AUTH_FAILED",
    )

    # the same callback sent twice at once: one connects, the other is refused
    twice = (await client.get(f"{BASE}/auth-url", headers=bh)).json()
    twice_state, twice_code = fake.grant(twice["auth_url"], sub="g-bob")
    first, second = await asyncio.gather(
        callback(bh, state=twice_state, code=twice_code), callback(bh, state=twice_state, code=twice_code)
    )
    assert sorted([first.status_code, second.status_code]) == [200, 400]
    assert (await client.get(f"{BASE}/status", headers=bh)).json()["status"] == "syncing"

    assert (await client.get(f"{BASE}/auth-url")).status_code == 401
    assert (await client.post(f"{BASE}/callback", json={"state": "x", "code": "y"})).status_code == 401
    assert (await callback(ah, code="no-state")).status_code in (400, 422)


async def test_scopes_accounts_and_reconnecting(
    client: AsyncTestClient[Any], fake: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")

    # the calendar box was unticked on the consent screen: refused, and the grant is withdrawn at Google
    resp = await connect(
        client, ah, fake, sub="g-anna", scope="openid https://www.googleapis.com/auth/userinfo.email"
    )
    assert code_of(resp) == (400, "GOOGLE_SCOPE_MISSING")
    assert fake.revoked == [fake.issued[-1]] and await account_of(anna["id"]) is None
    # an identity issued for another application is not accepted
    assert code_of(await connect(client, ah, fake, sub="g-anna", aud="another-app")) == (
        400,
        "GOOGLE_AUTH_FAILED",
    )

    assert (await connect(client, ah, fake, sub="g-anna")).status_code == 200
    anna_refresh = fake.issued[-1]
    # one Google account belongs to one user
    resp = await connect(client, bh, fake, sub="g-anna")
    assert code_of(resp) == (409, "GOOGLE_ACCOUNT_IN_USE")
    assert anna_refresh not in fake.revoked and await account_of(bob["id"]) is None
    assert (await client.get(f"{BASE}/status", headers=ah)).json()["status"] == "syncing"

    # connecting the same account again without a new refresh token keeps the old one
    assert (await connect(client, ah, fake, sub="g-anna", refresh=False)).status_code == 200
    account = await account_of(anna["id"])
    assert account is not None
    assert (
        secrets.decrypt(
            account.refresh_token_encrypted or "", owner=f"google-refresh:{anna['id']}", purpose="google"
        )
        == anna_refresh
    )
    assert [e.payload["reconnected"] for e in await events("calendar.google_connected")] == [False, True]
    # ...but a first connection without one is useless and refused
    assert code_of(await connect(client, bh, fake, sub="g-bob", refresh=False)) == (
        400,
        "GOOGLE_NO_REFRESH_TOKEN",
    )

    # another Google account replaces the previous one: its access is revoked and its events forgotten
    meeting = await add_event(org.id, anna["id"], title="Планёрка")
    await add_event(org.id, anna["id"], type="external_google", title="Личное из старого аккаунта")
    resp = await connect(client, ah, fake, sub="g-anna-work", email="anna@work.example")
    assert resp.status_code == 200 and resp.json()["google_email"] == "anna@work.example"
    assert anna_refresh in fake.revoked
    async with get_sessionmaker()() as session:
        left = list(await session.scalars(select(CalendarEvent.id)))
        accounts = await session.scalar(select(func.count()).select_from(CalendarGoogleAccount))
    assert left == [meeting] and accounts == 1
    assert [e.payload["reason"] for e in await events("calendar.google_disconnected")] == ["replaced"]

    # a connected organizer can ask for a Meet: the link is made later by the export worker
    resp = await client.post(
        "/api/v1/calendar/events",
        json={
            "title": "Созвон",
            "start_at": "2026-10-26T10:00:00Z",
            "end_at": "2026-10-26T11:00:00Z",
            "auto_create_google_meet": True,
        },
        headers=ah,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["conference"] == {"provider": "google_meet", "status": "pending"}
    assert resp.json()["meeting_url"] is None

    # no client credentials on the server: Google is simply off
    monkeypatch.setattr(get_settings(), "google_client_id", "")
    assert code_of(await client.get(f"{BASE}/auth-url", headers=bh)) == (503, "GOOGLE_NOT_CONFIGURED")


# --------------------------------------------------------------------------- 13: tokens


async def test_refresh_is_shared_and_lost_access_asks_to_reconnect(
    client: AsyncTestClient[Any], fake: FakeGoogle
) -> None:
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    assert (await connect(client, ah, fake, sub="g-anna")).status_code == 200
    first_access = fake.issued[-2]

    # still valid: no call to Google
    assert await token(anna["id"]) == first_access and fake.refresh_calls == 0

    # expired, five callers at once: Google is asked once, everybody gets the new token
    await expire_access(anna["id"])
    got = await asyncio.gather(*(token(anna["id"]) for _ in range(5)))
    assert fake.refresh_calls == 1 and len(set(got)) == 1 and got[0] != first_access
    account = await account_of(anna["id"])
    assert account is not None and account.last_refreshed_at is not None

    # Google rotates the refresh token: the new one is kept
    fake.rotate_refresh = True
    await expire_access(anna["id"])
    await token(anna["id"])
    rotated = fake.issued[-1]
    account = await account_of(anna["id"])
    assert account is not None
    assert (
        secrets.decrypt(
            account.refresh_token_encrypted or "", owner=f"google-refresh:{anna['id']}", purpose="google"
        )
        == rotated
    )

    # Google is down: a temporary failure, the connection stays as it is
    fake.refresh_failure = "503"
    await expire_access(anna["id"])
    with pytest.raises(google.GoogleUnavailableError):
        await token(anna["id"])
    assert (await client.get(f"{BASE}/status", headers=ah)).json()["status"] == "syncing"
    fake.refresh_failure = None

    # the user removed the app in their Google account: the connection has to be made again
    fake.revoke_user("g-anna")
    calls = fake.refresh_calls
    with pytest.raises(google_accounts.GoogleReconnectRequiredError):
        await token(anna["id"])
    account = await account_of(anna["id"])
    assert (
        account is not None
        and account.status == "reconnect_required"
        and account.last_error == "invalid_grant"
    )
    assert account.access_token_encrypted is None and account.refresh_token_encrypted is None
    assert (await client.get(f"{BASE}/status", headers=ah)).json()["status"] == "reconnect_required"
    events_resp = await client.get(
        "/api/v1/calendar/events", params={"start": at(26).isoformat(), "end": at(27).isoformat()}, headers=ah
    )
    assert events_resp.json()["sync"]["google"]["status"] == "reconnect_required"
    lost = await events("calendar.google_reconnect_required")
    assert len(lost) == 1 and lost[0].payload["reason"] == "invalid_grant" and lost[0].actor_id is None
    with pytest.raises(google_accounts.GoogleReconnectRequiredError):
        await token(anna["id"])
    assert fake.refresh_calls == calls + 1  # not asked again

    # connecting again brings it back
    assert (await connect(client, ah, fake, sub="g-anna")).status_code == 200
    assert (await client.get(f"{BASE}/status", headers=ah)).json()["status"] == "syncing"
    assert await token(anna["id"]) == fake.issued[-2]

    with pytest.raises(google_accounts.GoogleNotConnectedError):
        await token(str(uuid.uuid4()))


async def test_disconnect_revokes_and_forgets_only_google_data(
    client: AsyncTestClient[Any], fake: FakeGoogle
) -> None:
    org = await register(client)
    anna, ah = await org.employee("anna@example.com")
    bob, bh = await org.employee("bob@example.com")
    assert (await connect(client, ah, fake, sub="g-anna")).status_code == 200
    assert (await connect(client, bh, fake, sub="g-bob")).status_code == 200
    anna_refresh = next(t for t, v in fake.refresh_tokens.items() if v["sub"] == "g-anna")
    meeting = await add_event(org.id, anna["id"], title="Планёрка")
    invited = await add_event(org.id, await me(client, org.h), title="Встреча админа")
    for n in range(2):
        await add_event(org.id, anna["id"], type="external_google", title=f"Личное {n}")
    bobs_google = await add_event(org.id, bob["id"], type="external_google", title="Личное Бориса")
    await client.get(f"{BASE}/auth-url", headers=ah)  # an unfinished attempt

    resp = await client.delete(f"{BASE}/disconnect", headers=ah)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"connected": False, "status": "not_connected", "revoked_at_google": True}
    assert fake.revoked == [anna_refresh]
    assert all(anna_refresh not in url for url in fake.revoke_urls)  # in the body, not in the URL
    async with get_sessionmaker()() as session:
        kept = set(await session.scalars(select(CalendarEvent.id)))
        states = await session.scalar(
            select(func.count())
            .select_from(CalendarOAuthState)
            .where(CalendarOAuthState.user_id == uuid.UUID(anna["id"]))
        )
    assert kept == {meeting, invited, bobs_google} and states == 0
    assert await account_of(anna["id"]) is None and await account_of(bob["id"]) is not None
    assert (await client.get(f"{BASE}/status", headers=ah)).json()["status"] == "not_connected"
    # nothing can reach Google on Anna's behalf any more (exports, sync)
    with pytest.raises(google_accounts.GoogleNotConnectedError):
        await token(anna["id"])
    gone = await events("calendar.google_disconnected")
    assert [e.payload["reason"] for e in gone] == ["user"]

    # repeating is safe
    again = await client.delete(f"{BASE}/disconnect", headers=ah)
    assert again.status_code == 200 and again.json()["revoked_at_google"] is False
    assert len(await events("calendar.google_disconnected")) == 1

    # Google unreachable: disconnected all the same, and the answer says the revocation is not confirmed
    fake.revoke_failure = True
    resp = await client.delete(f"{BASE}/disconnect", headers=bh)
    assert resp.status_code == 200 and resp.json()["revoked_at_google"] is False
    assert await account_of(bob["id"]) is None
    fake.revoke_failure = False

    # and connecting again works
    assert (await connect(client, ah, fake, sub="g-anna")).status_code == 200
    assert (await client.delete(f"{BASE}/disconnect")).status_code == 401


def test_each_kind_of_secret_has_its_own_key(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    sealed = secrets.encrypt("1//refresh", owner="google-refresh:x", purpose="google")
    assert secrets.decrypt(sealed, owner="google-refresh:x", purpose="google") == "1//refresh"
    assert secrets.decrypt(sealed, owner="google-refresh:x", purpose="ai") is None
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "ai_secrets_key", base64.b64encode(b"a" * 32).decode())
    monkeypatch.setattr(settings, "google_tokens_key", "")
    secrets.encrypt("ai-key", owner="o")  # the AI key is configured
    with pytest.raises(secrets.SecretsNotConfiguredError, match="GOOGLE_TOKENS_KEY"):
        secrets.encrypt("1//refresh", owner="o", purpose="google")
    monkeypatch.setattr(settings, "google_tokens_key", "too-short")
    with pytest.raises(secrets.SecretsNotConfiguredError):
        secrets.encrypt("1//refresh", owner="o", purpose="google")


def test_access_log_hides_one_time_codes() -> None:
    from app.core.log_redaction import AccessLogRedactor, redact_query

    path = (
        "/calendar/google/callback?state=abc&iss=https://accounts.google.com&code=4/0Ab-secret&scope=openid"
    )
    assert redact_query(path) == (
        "/calendar/google/callback?state=[redacted]&iss=https://accounts.google.com&code=[redacted]&scope=openid"
    )
    assert (
        redact_query("/api/v1/calendar/events?start=2026-10-26") == "/api/v1/calendar/events?start=2026-10-26"
    )
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4", "GET", path, "1.1", 404),
        None,
    )
    assert AccessLogRedactor().filter(record) and "secret" not in record.getMessage()
    assert any(isinstance(f, AccessLogRedactor) for f in logging.getLogger("uvicorn.access").filters)
