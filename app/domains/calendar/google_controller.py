"""Connecting Google Calendar: /calendar/google/*. Every route acts on the caller's own account only."""

from datetime import datetime
from typing import Annotated, Literal

import msgspec
from litestar import Controller, delete, get, post
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.permissions import CurrentUser
from app.core.schemas import Schema
from app.db.base import GoogleAccountStatus
from app.db.models import CalendarGoogleAccount
from app.domains.calendar import google_accounts


class AuthUrlOut(Schema):
    # open it in the browser (a redirect, not a popup blocked by the browser)
    auth_url: str
    # the client keeps nothing: Google returns the same value to the redirect page
    state: str
    expires_at: datetime


class CallbackIn(Schema):
    """Everything Google appended to the redirect page URL: `state` and either `code` or `error`."""

    state: Annotated[str, msgspec.Meta(min_length=1, max_length=512)]
    code: Annotated[str, msgspec.Meta(min_length=1, max_length=2048)] | None = None
    error: Annotated[str, msgspec.Meta(max_length=128)] | None = None


class GoogleConnectionOut(Schema):
    connected: bool
    # syncing: the import is queued or running; error: it failed (see sync_error)
    status: Literal["not_connected", "connected", "syncing", "synced", "error", "reconnect_required"]
    # the Google account linked to the calendar; shown only to its owner
    google_email: str | None
    scopes: list[str]
    connected_at: datetime | None
    last_synced_at: datetime | None
    # the period Google events were imported for
    window_start: datetime | None
    window_end: datetime | None
    calendar_timezone: str | None
    # machine code of the last failed import: google_unavailable, access_lost, reconnect_required...
    sync_error: str | None


class DisconnectOut(Schema):
    connected: bool
    status: Literal["not_connected"]
    # whether Google confirmed that the app's access was withdrawn; if not, the user can remove it
    # in the Google account settings (Security -> Third-party access)
    revoked_at_google: bool


def to_connection(account: CalendarGoogleAccount | None) -> GoogleConnectionOut:
    if account is None:
        return GoogleConnectionOut(
            connected=False,
            status="not_connected",
            google_email=None,
            scopes=[],
            connected_at=None,
            last_synced_at=None,
            window_start=None,
            window_end=None,
            calendar_timezone=None,
            sync_error=None,
        )
    return GoogleConnectionOut(
        connected=True,
        status=google_accounts.sync_status(account),  # type: ignore[arg-type]
        google_email=account.google_email,
        scopes=list(account.scopes or []),
        connected_at=account.connected_at,
        last_synced_at=account.last_synced_at,
        window_start=account.sync_window_start,
        window_end=account.sync_window_end,
        calendar_timezone=account.calendar_timezone,
        sync_error=account.sync_error,
    )


class CalendarGoogleController(Controller):
    path = "/calendar/google"
    tags = ["Calendar"]

    @get("/auth-url")
    async def auth_url(self, db_session: AsyncSession, current_user: CurrentUser) -> AuthUrlOut:
        """Start connecting Google Calendar: Google's consent page for the caller. The link works
        once and for GOOGLE_OAUTH_STATE_TTL_SECONDS (10 minutes)."""
        started = await google_accounts.start(db_session, current_user, get_settings())
        return AuthUrlOut(auth_url=started.auth_url, state=started.state, expires_at=started.expires_at)

    @post("/callback", status_code=200)
    async def callback(
        self, db_session: AsyncSession, current_user: CurrentUser, data: CallbackIn
    ) -> GoogleConnectionOut:
        """Finish connecting: the redirect page posts what Google gave it. Only the user who started
        the attempt can finish it, and only once."""
        account = await google_accounts.complete(
            db_session, current_user, get_settings(), state=data.state, code=data.code, error=data.error
        )
        return to_connection(account)

    @post("/sync", status_code=202)
    async def sync(self, db_session: AsyncSession, current_user: CurrentUser) -> GoogleConnectionOut:
        """Bring the caller's Google events up to date in the background (the "refresh" button).
        Requests while a sync is already waiting are folded into it."""
        account = await google_accounts.get_account(db_session, current_user)
        if account is None:
            raise google_accounts.GoogleNotConnectedError("Google Calendar is not connected")
        if account.status != GoogleAccountStatus.active:
            raise google_accounts.GoogleReconnectRequiredError("Connect Google Calendar again")
        await google_accounts.enqueue_sync(db_session, account, "manual")
        return to_connection(account)

    @get("/status")
    async def status(self, db_session: AsyncSession, current_user: CurrentUser) -> GoogleConnectionOut:
        """The caller's Google connection. Google itself is not called."""
        return to_connection(await google_accounts.get_account(db_session, current_user))

    @delete("/disconnect", status_code=200)
    async def disconnect(self, db_session: AsyncSession, current_user: CurrentUser) -> DisconnectOut:
        """Disconnect Google: the access is revoked at Google, tokens and the local copy of Google
        events are deleted. Meetings and study slots stay. Repeating it is safe."""
        revoked = await google_accounts.disconnect(db_session, current_user, get_settings())
        return DisconnectOut(connected=False, status="not_connected", revoked_at_google=bool(revoked))
