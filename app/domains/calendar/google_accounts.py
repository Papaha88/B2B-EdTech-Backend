"""Connecting a Google account to a user's calendar: start, callback, token refresh, disconnect.

The flow is the server-side authorization code flow with PKCE:

1. `start` creates a one-time `state` bound to the user and returns Google's consent URL;
2. Google sends the user back to the client page (GOOGLE_REDIRECT_URI) with `code` and `state`;
3. the client posts both to `complete`; the state is consumed in its own transaction first, so a
   failed or repeated callback can never use it again; then the code is exchanged for tokens.

Tokens are encrypted with GOOGLE_TOKENS_KEY. Only this module decrypts them, and only to call Google.
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import case, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core import secrets
from app.core.audit import record_action
from app.core.errors import AppError, ConflictError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.db.base import CalendarEventType, GoogleAccountStatus, utcnow
from app.db.models import CalendarEvent, CalendarGoogleAccount, CalendarGoogleSyncJob, CalendarOAuthState
from app.db.session import get_sessionmaker
from app.domains.calendar import google

logger = logging.getLogger("app.calendar.google")

# refresh a little before Google's expiry so a token never dies in the middle of a call
REFRESH_MARGIN = timedelta(seconds=60)
PURPOSE = "google"


class OAuthStateError(AppError):
    status_code = 400
    code = "OAUTH_STATE_INVALID"
    title = "The Google connection attempt is not valid"


class GoogleAccessDeniedError(AppError):
    status_code = 400
    code = "GOOGLE_ACCESS_DENIED"
    title = "Access to Google Calendar was not granted"


class GoogleScopeMissingError(AppError):
    status_code = 400
    code = "GOOGLE_SCOPE_MISSING"
    title = "Access to the calendar was not granted"


class GoogleNotConnectedError(AppError):
    status_code = 409
    code = "GOOGLE_NOT_CONNECTED"
    title = "Google Calendar is not connected"


class GoogleReconnectRequiredError(AppError):
    status_code = 409
    code = "GOOGLE_RECONNECT_REQUIRED"
    title = "Google Calendar has to be connected again"


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def _seal(value: str, owner: str) -> str:
    return secrets.encrypt(value, owner=owner, purpose=PURPOSE)


def _open(value: str | None, owner: str) -> str | None:
    return secrets.decrypt(value, owner=owner, purpose=PURPOSE) if value else None


def _token_owner(account: CalendarGoogleAccount, kind: str) -> str:
    # bound to the user: a ciphertext copied to somebody else's row does not decrypt
    return f"google-{kind}:{account.user_id}"


# --------------------------------------------------------------------------- start


@dataclass(frozen=True, slots=True)
class Started:
    auth_url: str
    state: str
    expires_at: datetime


async def start(session: AsyncSession, user: CurrentUser, settings: Settings) -> Started:
    google.check_configured(settings)
    now = utcnow()
    # the user's previous attempts are over once a new one starts
    await session.execute(
        delete(CalendarOAuthState).where(
            CalendarOAuthState.user_id == user.id,
            or_(CalendarOAuthState.used_at.is_not(None), CalendarOAuthState.expires_at < now),
        )
    )
    state, verifier = google.new_state(), google.new_code_verifier()
    expires_at = now + timedelta(seconds=settings.google_oauth_state_ttl_seconds)
    state_hash = _hash(state)
    session.add(
        CalendarOAuthState(
            id=uuid.uuid4(),
            organization_id=user.organization_id,
            user_id=user.id,
            state_hash=state_hash,
            code_verifier_encrypted=_seal(verifier, f"google-pkce:{state_hash}"),
            redirect_uri=settings.google_redirect_uri,
            expires_at=expires_at,
        )
    )
    await session.flush()
    url = google.authorization_url(
        settings, state=state, verifier=verifier, redirect_uri=settings.google_redirect_uri
    )
    return Started(auth_url=url, state=state, expires_at=expires_at)


# --------------------------------------------------------------------------- callback


async def _consume_state(
    sessionmaker: async_sessionmaker[AsyncSession], user: CurrentUser, state: str
) -> tuple[str, str]:
    """Mark the state used in a transaction of its own and return (code verifier, redirect URI).

    Unknown, somebody else's, already used and expired states all give the same error. The state
    is spent even if everything after this fails: a callback cannot be replayed.
    """
    state_hash = _hash(state)
    async with sessionmaker() as session, session.begin():
        row = await session.scalar(
            select(CalendarOAuthState)
            .where(
                CalendarOAuthState.state_hash == state_hash,
                CalendarOAuthState.user_id == user.id,
                CalendarOAuthState.organization_id == user.organization_id,
            )
            .with_for_update()
        )
        if row is None or row.used_at is not None or row.expires_at <= utcnow():
            raise OAuthStateError("The connection link is unknown, used or expired: start again")
        row.used_at = utcnow()
        verifier = _open(row.code_verifier_encrypted, f"google-pkce:{state_hash}")
        redirect_uri = row.redirect_uri
    if verifier is None:
        raise OAuthStateError("The connection attempt cannot be read any more: start again")
    return verifier, redirect_uri


async def complete(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    *,
    state: str,
    code: str | None,
    error: str | None,
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
) -> CalendarGoogleAccount:
    google.check_configured(settings)
    verifier, redirect_uri = await _consume_state(sessionmaker or get_sessionmaker(), user, state)
    if error or not code:
        if error == "access_denied":
            raise GoogleAccessDeniedError("Access to Google Calendar was not granted")
        raise google.GoogleError("Google did not complete the authorization")
    try:
        tokens = await google.exchange_code(settings, code=code, verifier=verifier, redirect_uri=redirect_uri)
    except google.GoogleInvalidGrantError:
        raise google.GoogleError(
            "The authorization code is invalid or already used: start again", code="GOOGLE_CODE_INVALID"
        ) from None
    if google.CALENDAR_SCOPE not in tokens.scopes:
        # the user unticked the calendar on Google's consent screen: nothing to keep
        await google.revoke(settings, tokens.refresh_token or tokens.access_token)
        raise GoogleScopeMissingError("Allow access to Google Calendar on the consent screen and try again")
    subject = tokens.claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise google.GoogleError("Google did not say which account was connected")
    email = tokens.claims.get("email")
    return await _store(session, user, settings, tokens, subject, email if isinstance(email, str) else None)


async def _store(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    tokens: google.TokenSet,
    subject: str,
    email: str | None,
) -> CalendarGoogleAccount:
    taken = await session.scalar(
        select(CalendarGoogleAccount.user_id).where(
            CalendarGoogleAccount.google_subject == subject, CalendarGoogleAccount.user_id != user.id
        )
    )
    if taken is not None:
        # no revocation here: the grant at Google is shared with the user who already has it
        raise ConflictError(
            "This Google account is already connected by another user", code="GOOGLE_ACCOUNT_IN_USE"
        )
    account = await session.scalar(
        select(CalendarGoogleAccount).where(CalendarGoogleAccount.user_id == user.id).with_for_update()
    )
    if account is not None and account.google_subject != subject:
        # another Google account replaces the previous one: forget everything of the old one
        await _forget(session, settings, account, user, reason="replaced")
        account = None
    refresh_token = tokens.refresh_token
    if refresh_token is None and account is not None:
        refresh_token = _open(account.refresh_token_encrypted, _token_owner(account, "refresh"))
    if refresh_token is None:
        await google.revoke(settings, tokens.access_token)
        raise google.GoogleError(
            "Google did not issue offline access: remove the app in your Google account settings and try again",
            code="GOOGLE_NO_REFRESH_TOKEN",
        )
    created = account is None
    if account is None:
        account = CalendarGoogleAccount(
            id=uuid.uuid4(), organization_id=user.organization_id, user_id=user.id, google_subject=subject
        )
        session.add(account)
    now = utcnow()
    account.google_email = email
    account.scopes = sorted(tokens.scopes)
    account.status = GoogleAccountStatus.active
    account.access_token_encrypted = _seal(tokens.access_token, _token_owner(account, "access"))
    account.access_token_expires_at = tokens.expires_at
    account.refresh_token_encrypted = _seal(refresh_token, _token_owner(account, "refresh"))
    account.connected_at = now
    account.last_refreshed_at = now
    account.last_error = None
    try:
        async with session.begin_nested():
            await session.flush()
    except IntegrityError:
        # the same Google account was connected by another user at the same moment
        raise ConflictError(
            "This Google account is already connected by another user", code="GOOGLE_ACCOUNT_IN_USE"
        ) from None
    _record(session, user, account, "calendar.google_connected", reconnected=not created)
    await enqueue_import(session, account, "connected" if created else "reconnected")
    from app.domains.calendar import google_export  # noqa: PLC0415 - google_export depends on this module

    await google_export.backfill(session, account)
    return account


# --------------------------------------------------------------------------- tokens


async def access_token(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, user_id: uuid.UUID
) -> str:
    """A valid access token of the user's Google account, refreshed if it is about to expire.

    Concurrent callers wait on the account row, and the second one finds the token the first one
    has just refreshed: Google is asked once. When Google refuses the refresh token, the account is
    marked `reconnect_required` (committed) and GoogleReconnectRequiredError is raised.
    """
    lost = False
    async with sessionmaker() as session, session.begin():
        account = await session.scalar(
            select(CalendarGoogleAccount).where(CalendarGoogleAccount.user_id == user_id).with_for_update()
        )
        if account is None:
            raise GoogleNotConnectedError("Google Calendar is not connected")
        if account.status != GoogleAccountStatus.active:
            raise GoogleReconnectRequiredError("Connect Google Calendar again")
        current = _open(account.access_token_encrypted, _token_owner(account, "access"))
        expires = account.access_token_expires_at
        if current and expires and expires - REFRESH_MARGIN > utcnow():
            return current
        refresh_token = _open(account.refresh_token_encrypted, _token_owner(account, "refresh"))
        tokens: google.TokenSet | None = None
        if refresh_token is None:
            lost = True  # unreadable (rotated key) or missing: only a new connection helps
            account.last_error = "refresh_token_unreadable"
        else:
            try:
                tokens = await google.refresh(settings, refresh_token)
            except google.GoogleInvalidGrantError:
                lost = True
                account.last_error = "invalid_grant"
        if tokens is not None and google.CALENDAR_SCOPE not in tokens.scopes:
            lost, tokens = True, None
            account.last_error = "scope_missing"
        if lost:
            _lose(session, account, account.last_error or "invalid_grant")
        else:
            assert tokens is not None
            account.access_token_encrypted = _seal(tokens.access_token, _token_owner(account, "access"))
            account.access_token_expires_at = tokens.expires_at
            if tokens.refresh_token:  # Google may rotate it
                account.refresh_token_encrypted = _seal(
                    tokens.refresh_token, _token_owner(account, "refresh")
                )
            account.scopes = sorted(tokens.scopes)
            account.last_refreshed_at = utcnow()
            account.last_error = None
            return tokens.access_token
    raise GoogleReconnectRequiredError(
        "Google no longer accepts the connection: connect Google Calendar again"
    )


# --------------------------------------------------------------------------- disconnect


async def _forget(
    session: AsyncSession,
    settings: Settings,
    account: CalendarGoogleAccount,
    user: CurrentUser | None,
    *,
    reason: str,
) -> bool:
    """Revoke the access at Google, drop the tokens and the local copy of the account's events.

    Internal meetings and study slots stay; copies already written to Google stay in Google.
    Returns whether Google confirmed the revocation.
    """
    token = _open(account.refresh_token_encrypted, _token_owner(account, "refresh")) or _open(
        account.access_token_encrypted, _token_owner(account, "access")
    )
    await session.execute(
        delete(CalendarEvent).where(
            CalendarEvent.owner_id == account.user_id,
            CalendarEvent.type == CalendarEventType.external_google,
        )
    )
    _record(session, user, account, "calendar.google_disconnected", reason=reason)
    await session.delete(account)
    await session.flush()
    return await google.revoke(settings, token) if token else False


async def disconnect(session: AsyncSession, user: CurrentUser, settings: Settings) -> bool | None:
    """Disconnect the user's Google account. None when nothing was connected (repeating is safe)."""
    account = await session.scalar(
        select(CalendarGoogleAccount)
        .where(
            CalendarGoogleAccount.user_id == user.id,
            CalendarGoogleAccount.organization_id == user.organization_id,
        )
        .with_for_update()
    )
    await session.execute(delete(CalendarOAuthState).where(CalendarOAuthState.user_id == user.id))
    if account is None:
        return None
    return await _forget(session, settings, account, user, reason="user")


# --------------------------------------------------------------------------- reading


async def get_account(session: AsyncSession, user: CurrentUser) -> CalendarGoogleAccount | None:
    return await session.scalar(
        select(CalendarGoogleAccount).where(
            CalendarGoogleAccount.user_id == user.id,
            CalendarGoogleAccount.organization_id == user.organization_id,
        )
    )


def sync_status(account: CalendarGoogleAccount | None) -> str:
    """not_connected | reconnect_required | syncing | error | synced | connected"""
    if account is None:
        return "not_connected"
    if account.status == GoogleAccountStatus.reconnect_required:
        return "reconnect_required"
    if account.sync_state in ("pending", "running"):
        return "syncing"
    if account.sync_state == "error":
        return "error"
    return "synced" if account.last_synced_at else "connected"


def is_fresh(account: CalendarGoogleAccount | None) -> bool:
    """Does the local copy reflect the Google calendar (for Free/Busy)?"""
    return (
        account is not None
        and account.status == GoogleAccountStatus.active
        and account.last_synced_at is not None
        and account.sync_state != "error"
    )


# --------------------------------------------------------------------------- import queue


async def enqueue_sync(
    session: AsyncSession, account: CalendarGoogleAccount, reason: str, *, kind: str = "incremental"
) -> bool:
    """Ask for a sync of the account's calendar. A request that finds one already waiting is folded
    into it (a full request turns a waiting incremental one into a full one). Returns whether a new
    job was queued."""
    new_id = uuid.uuid4()
    stmt = pg_insert(CalendarGoogleSyncJob).values(
        id=new_id,
        organization_id=account.organization_id,
        account_id=account.id,
        user_id=account.user_id,
        kind=kind,
        reason=reason,
        status="queued",
        attempts=0,
        available_at=utcnow(),
        imported=0,
        removed=0,
        pages=0,
    )
    result = await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[CalendarGoogleSyncJob.account_id],
            index_where=text("status = 'queued'"),
            set_={
                "kind": case(
                    (or_(stmt.excluded.kind == "full", CalendarGoogleSyncJob.kind == "full"), "full"),
                    else_="incremental",
                ),
                # somebody is waiting for the result now: do not let an earlier retry pause hold it back
                "available_at": func.least(CalendarGoogleSyncJob.available_at, stmt.excluded.available_at),
            },
        ).returning(CalendarGoogleSyncJob.id)
    )
    created = result.scalar_one() == new_id
    if account.sync_state != "running":
        account.sync_state = "pending"
    account.sync_error = None
    return created


async def enqueue_import(session: AsyncSession, account: CalendarGoogleAccount, reason: str) -> None:
    """Queue a full import (after connecting or reconnecting)."""
    await enqueue_sync(session, account, reason, kind="full")


async def request_sync_if_stale(
    session: AsyncSession, account: CalendarGoogleAccount, settings: Settings
) -> bool:
    """Opening one's own calendar: ask for a sync if the copy is older than GOOGLE_SYNC_ON_VIEW_SECONDS.
    Only a queue entry is written; the request itself never waits for Google."""
    if (
        account.status != GoogleAccountStatus.active
        or account.sync_state != "idle"
        or account.last_synced_at is None
        or account.last_synced_at > utcnow() - timedelta(seconds=settings.google_sync_on_view_seconds)
    ):
        return False
    await enqueue_sync(session, account, "view")
    return True


async def expire_access_token(sessionmaker: async_sessionmaker[AsyncSession], account_id: uuid.UUID) -> None:
    """Google rejected the access token before its time: the next call refreshes it."""
    async with sessionmaker() as session, session.begin():
        await session.execute(
            update(CalendarGoogleAccount)
            .where(CalendarGoogleAccount.id == account_id)
            .values(access_token_expires_at=utcnow() - timedelta(seconds=1))
        )


async def mark_reconnect_required(session: AsyncSession, account_id: uuid.UUID, reason: str) -> None:
    account = await session.scalar(
        select(CalendarGoogleAccount).where(CalendarGoogleAccount.id == account_id).with_for_update()
    )
    if account is not None and account.status == GoogleAccountStatus.active:
        account.last_error = reason
        _lose(session, account, reason)


def _lose(session: AsyncSession, account: CalendarGoogleAccount, reason: str) -> None:
    """The connection no longer works: drop the tokens, the user has to connect again."""
    account.status = GoogleAccountStatus.reconnect_required
    account.access_token_encrypted = None
    account.access_token_expires_at = None
    account.refresh_token_encrypted = None
    _record(session, None, account, "calendar.google_reconnect_required", reason=reason)


async def accounts_of(
    session: AsyncSession, organization_id: uuid.UUID, user_ids: list[uuid.UUID]
) -> dict[uuid.UUID, CalendarGoogleAccount]:
    if not user_ids:
        return {}
    rows = await session.scalars(
        select(CalendarGoogleAccount).where(
            CalendarGoogleAccount.organization_id == organization_id,
            CalendarGoogleAccount.user_id.in_(user_ids),
        )
    )
    return {account.user_id: account for account in rows}


async def purge_states(sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    """Worker: forget connection attempts that were used or have expired."""
    async with sessionmaker() as session, session.begin():
        result = await session.execute(
            delete(CalendarOAuthState).where(
                or_(CalendarOAuthState.used_at.is_not(None), CalendarOAuthState.expires_at < utcnow())
            )
        )
        return result.rowcount or 0


# --------------------------------------------------------------------------- side records


def _record(
    session: AsyncSession,
    user: CurrentUser | None,
    account: CalendarGoogleAccount,
    action: str,
    **details: object,
) -> None:
    """Audit and outbox carry ids and reasons only: no tokens, no Google e-mail address."""
    emit_event(
        session,
        action,
        aggregate_type="calendar_google_account",
        aggregate_id=account.id,
        actor_id=user.id if user else None,
        organization_id=account.organization_id,
        payload={"user_id": account.user_id, "account_id": account.id, **details},
    )
    record_action(
        session,
        organization_id=account.organization_id,
        actor_id=user.id if user else None,
        actor_type="user" if user else "system",
        action=action,
        target_type="calendar_google_account",
        target_id=account.id,
        metadata={"user_id": account.user_id, **details},
    )
