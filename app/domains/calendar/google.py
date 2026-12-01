"""Talking to Google's OAuth 2.0 endpoints: authorization URL, code exchange, refresh, revocation.

Nothing here touches the database. Tokens are only passed through: they are never logged, never put
into a URL and never included in an error. Google's own error text is not forwarded either - only
its machine code (`invalid_grant`, `invalid_client`...).
"""

import base64
import hashlib
import json
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import Settings
from app.core.errors import AppError
from app.db.base import utcnow

logger = logging.getLogger("app.calendar.google")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint, not a password
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CALENDAR_API = "https://www.googleapis.com/calendar/v3"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
# the minimum: the calendar itself, plus who the account is (to show it and to keep it to one user)
SCOPES = ("openid", "email", CALENDAR_SCOPE)
ISSUERS = ("https://accounts.google.com", "accounts.google.com")

# tests replace Google with an httpx.MockTransport
_transport: httpx.AsyncBaseTransport | None = None


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    global _transport
    _transport = transport


def client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=settings.google_http_timeout_seconds, transport=_transport, follow_redirects=False
    )


# --------------------------------------------------------------------------- errors


class GoogleError(AppError):
    status_code = 400
    code = "GOOGLE_AUTH_FAILED"
    title = "Google authorization failed"


class GoogleNotConfiguredError(GoogleError):
    status_code = 503
    code = "GOOGLE_NOT_CONFIGURED"
    title = "Google Calendar is not configured on the server"


class GoogleUnavailableError(GoogleError):
    """Google did not answer or answered 5xx: worth retrying later, nothing is changed."""

    status_code = 502
    code = "GOOGLE_UNAVAILABLE"
    title = "Google is not available"

    def __init__(self, detail: str | None = None, **kwargs: Any) -> None:
        super().__init__(detail, extra={"retryable": True}, **kwargs)


class GoogleInvalidGrantError(GoogleError):
    """The code or refresh token is no longer valid: used, expired, revoked by the user."""

    code = "GOOGLE_INVALID_GRANT"


# --------------------------------------------------------------------------- authorization URL


def check_configured(settings: Settings) -> None:
    if not settings.google_client_id or not settings.google_client_secret.get_secret_value():
        raise GoogleNotConfiguredError(
            "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to connect Google Calendar"
        )


def new_state() -> str:
    return secrets.token_urlsafe(32)


def new_code_verifier() -> str:
    """PKCE verifier: 43-128 characters of [A-Za-z0-9-._~] (RFC 7636)."""
    return secrets.token_urlsafe(64)[:96]


def code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def authorization_url(settings: Settings, *, state: str, verifier: str, redirect_uri: str) -> str:
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        # a refresh token is issued only for offline access, and only on a consent screen:
        # prompt=consent makes reconnecting return a new one too
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urlencode(params)}"


# --------------------------------------------------------------------------- token endpoint


@dataclass(slots=True)
class TokenSet:
    access_token: str
    expires_at: datetime
    scopes: frozenset[str]
    refresh_token: str | None = None
    claims: dict[str, Any] = field(default_factory=dict)

    def __repr__(self) -> str:  # never print tokens, not even by accident
        return f"TokenSet(expires_at={self.expires_at.isoformat()}, scopes={sorted(self.scopes)})"


def _error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "unknown"
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) and code.isascii() and len(code) <= 64 else "unknown"


async def _token_request(settings: Settings, form: dict[str, str], action: str) -> dict[str, Any]:
    form = {
        **form,
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret.get_secret_value(),
    }
    try:
        async with client(settings) as http:
            response = await http.post(TOKEN_URL, data=form, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        logger.warning("google %s: request failed (%s)", action, type(exc).__name__)
        raise GoogleUnavailableError("Google did not answer, try again later") from None
    if response.status_code >= 500:
        logger.warning("google %s: HTTP %s", action, response.status_code)
        raise GoogleUnavailableError("Google is temporarily unavailable, try again later")
    if response.status_code != 200:
        error = _error_code(response)
        logger.warning("google %s: HTTP %s %s", action, response.status_code, error)
        if error == "invalid_grant":
            raise GoogleInvalidGrantError("Google did not accept the authorization")
        if error in ("invalid_client", "unauthorized_client"):
            raise GoogleNotConfiguredError("Google rejected the client credentials of the server")
        raise GoogleError("Google did not accept the request")
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("access_token"), str):
        logger.warning("google %s: unexpected response", action)
        raise GoogleUnavailableError("Google returned an unexpected answer")
    return body


def _token_set(body: dict[str, Any], settings: Settings) -> TokenSet:
    expires_in = body.get("expires_in")
    seconds = (
        int(expires_in) if isinstance(expires_in, int | float | str) and str(expires_in).isdigit() else 3600
    )
    scopes = frozenset(str(body.get("scope") or "").split())
    claims = parse_id_token(body["id_token"], settings) if isinstance(body.get("id_token"), str) else {}
    refresh = body.get("refresh_token")
    return TokenSet(
        access_token=body["access_token"],
        expires_at=utcnow() + timedelta(seconds=max(seconds, 0)),
        scopes=scopes,
        refresh_token=refresh if isinstance(refresh, str) and refresh else None,
        claims=claims,
    )


async def exchange_code(settings: Settings, *, code: str, verifier: str, redirect_uri: str) -> TokenSet:
    body = await _token_request(
        settings,
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        },
        "code exchange",
    )
    return _token_set(body, settings)


async def refresh(settings: Settings, refresh_token: str) -> TokenSet:
    body = await _token_request(
        settings, {"grant_type": "refresh_token", "refresh_token": refresh_token}, "token refresh"
    )
    return _token_set(body, settings)


async def revoke(settings: Settings, token: str) -> bool:
    """Withdraw the app's access at Google. The token goes in the body, never in the URL.
    Returns whether Google confirmed it; failures are logged, not raised."""
    try:
        async with client(settings) as http:
            response = await http.post(REVOKE_URL, data={"token": token})
    except httpx.HTTPError as exc:
        logger.warning("google revoke: request failed (%s)", type(exc).__name__)
        return False
    if response.status_code == 200:
        return True
    # 400 invalid_token: already revoked or expired - the access is gone either way
    error = _error_code(response)
    logger.info("google revoke: HTTP %s %s", response.status_code, error)
    return response.status_code == 400 and error == "invalid_token"


# --------------------------------------------------------------------------- identity


def parse_id_token(id_token: str, settings: Settings) -> dict[str, Any]:
    """Claims of the ID token received straight from Google's token endpoint over TLS.

    Google's OpenID Connect guide allows skipping the signature check for a token obtained this way;
    the audience, issuer and expiry are still checked so a token meant for another app is refused.
    """
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except IndexError, ValueError:
        raise GoogleError("Google returned an unreadable identity") from None
    if not isinstance(claims, dict):
        raise GoogleError("Google returned an unreadable identity")
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    expires = claims.get("exp")
    if (
        settings.google_client_id not in audiences
        or claims.get("iss") not in ISSUERS
        or not isinstance(claims.get("sub"), str)
        or not isinstance(expires, int | float)
        or expires < utcnow().timestamp() - 300
    ):
        raise GoogleError("Google returned an identity for another application")
    return claims


async def ping_calendar(settings: Settings, access_token: str) -> int:
    """Smallest call that proves the token works for the calendar: one event of the primary calendar.
    Returns the HTTP status."""
    try:
        async with client(settings) as http:
            response = await http.get(
                f"{CALENDAR_API}/calendars/primary/events",
                params={"maxResults": 1, "fields": "timeZone"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError:
        raise GoogleUnavailableError("Google did not answer, try again later") from None
    return response.status_code


# --------------------------------------------------------------------------- Calendar API

# only what the import uses; other attendees' addresses are not even requested
EVENT_FIELDS = (
    "nextPageToken,nextSyncToken,timeZone,"
    "items(id,status,summary,description,start,end,transparency,eventType,recurringEventId,"
    "iCalUID,etag,updated,hangoutLink,conferenceData(entryPoints(entryPointType,uri)),"
    "attendees(self,responseStatus),extendedProperties/private)"
)


class GoogleAuthExpiredError(GoogleError):
    """401 from the Calendar API: the access token is no longer accepted."""

    status_code = 502
    code = "GOOGLE_AUTH_EXPIRED"


class GoogleAccessLostError(GoogleError):
    """403 that is not a rate limit: the calendar permission is gone."""

    status_code = 409
    code = "GOOGLE_ACCESS_LOST"


class GoogleSyncTokenExpiredError(GoogleError):
    """410 (or 400 on a request with a cursor): the cursor is no longer valid, a full import is needed."""

    status_code = 409
    code = "GOOGLE_SYNC_TOKEN_EXPIRED"


def _api_reason(response: httpx.Response) -> str:
    try:
        body = response.json()
        errors = body["error"].get("errors") or [{}]
        reason = errors[0].get("reason") or body["error"].get("status") or "unknown"
    except ValueError, KeyError, AttributeError, TypeError:
        return "unknown"
    return reason if isinstance(reason, str) and reason.isascii() and len(reason) <= 64 else "unknown"


async def list_events(
    settings: Settings,
    access_token: str,
    *,
    time_min: datetime | None = None,
    time_max: datetime | None = None,
    page_token: str | None = None,
    sync_token: str | None = None,
) -> dict[str, Any]:
    """One page of events of the primary calendar, recurring events expanded into instances."""
    params: dict[str, Any] = {
        "singleEvents": "true",
        "maxResults": settings.google_import_page_size,
        "fields": EVENT_FIELDS,
    }
    if sync_token:
        params["syncToken"] = sync_token  # Google refuses timeMin/timeMax together with it
    else:
        if time_min is not None:
            params["timeMin"] = time_min.isoformat().replace("+00:00", "Z")
        if time_max is not None:
            params["timeMax"] = time_max.isoformat().replace("+00:00", "Z")
    if page_token:
        params["pageToken"] = page_token
    try:
        async with client(settings) as http:
            response = await http.get(
                f"{CALENDAR_API}/calendars/primary/events",
                params=params,
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError as exc:
        logger.warning("google events.list: request failed (%s)", type(exc).__name__)
        raise GoogleUnavailableError("Google did not answer, try again later") from None
    if response.status_code == 200:
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("items", []), list):
            raise GoogleUnavailableError("Google returned an unexpected answer")
        return body
    reason = _api_reason(response)
    logger.warning("google events.list: HTTP %s %s", response.status_code, reason)
    if response.status_code == 401:
        raise GoogleAuthExpiredError("Google did not accept the access token")
    # 410 is the documented answer for an expired cursor; a cursor Google cannot read at all comes back
    # as 400 "invalid" (seen on the real API). Either way only a full import helps.
    if response.status_code == 410 or (response.status_code == 400 and sync_token):
        raise GoogleSyncTokenExpiredError("The Google sync cursor is no longer valid")
    if (
        response.status_code == 429
        or response.status_code >= 500
        or reason
        in (
            "rateLimitExceeded",
            "userRateLimitExceeded",
            "quotaExceeded",
        )
    ):
        raise GoogleUnavailableError("Google asked to slow down, try again later")
    if response.status_code == 403:
        raise GoogleAccessLostError("Google no longer allows reading the calendar")
    raise GoogleError("Google did not accept the calendar request", code="GOOGLE_CALENDAR_ERROR")


def _raise_for_write(response: httpx.Response, action: str) -> None:
    """Error classes of a write to the Calendar API (insert, update, delete)."""
    reason = _api_reason(response)
    logger.warning("google %s: HTTP %s %s", action, response.status_code, reason)
    if response.status_code == 401:
        raise GoogleAuthExpiredError("Google did not accept the access token")
    if (
        response.status_code == 429
        or response.status_code >= 500
        or reason
        in (
            "rateLimitExceeded",
            "userRateLimitExceeded",
            "quotaExceeded",
        )
    ):
        raise GoogleUnavailableError("Google asked to slow down, try again later")
    if response.status_code == 403:
        raise GoogleAccessLostError("Google no longer allows writing to the calendar")
    raise GoogleError("Google did not accept the calendar change", code="GOOGLE_CALENDAR_ERROR")


async def _write(
    settings: Settings,
    access_token: str,
    method: str,
    path: str,
    action: str,
    body: dict[str, Any] | None = None,
    *,
    conference_version: int = 0,
) -> httpx.Response:
    # the platform writes a private copy: Google must not e-mail anybody about it
    params: dict[str, Any] = {"sendUpdates": "none"}
    if conference_version:
        # 1: the body's conferenceData is applied (create a Meet, or remove one when absent);
        # 0 (default): Google leaves an existing conference of the event as it is
        params["conferenceDataVersion"] = conference_version
    try:
        async with client(settings) as http:
            return await http.request(
                method,
                f"{CALENDAR_API}/calendars/primary/events{path}",
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError as exc:
        logger.warning("google %s: request failed (%s)", action, type(exc).__name__)
        raise GoogleUnavailableError("Google did not answer, try again later") from None


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def insert_event(
    settings: Settings, access_token: str, body: dict[str, Any], *, conference_version: int = 0
) -> dict[str, Any] | None:
    """Create an event with the id given in `body` and return Google's copy of it. None when that id
    already exists in the calendar (written before, or deleted: Google keeps deleted ids)."""
    response = await _write(
        settings, access_token, "POST", "", "events.insert", body, conference_version=conference_version
    )
    if response.status_code in (200, 201):
        return _json(response)
    if response.status_code == 409:
        return None
    _raise_for_write(response, "events.insert")
    return None


async def update_event(
    settings: Settings, access_token: str, event_id: str, body: dict[str, Any], *, conference_version: int = 0
) -> dict[str, Any] | None:
    """Replace the event (a deleted one comes back: the body says status=confirmed) and return
    Google's copy. None when Google does not know the id at all."""
    response = await _write(
        settings,
        access_token,
        "PUT",
        f"/{event_id}",
        "events.update",
        body,
        conference_version=conference_version,
    )
    if response.status_code == 200:
        return _json(response)
    if response.status_code in (404, 410):
        return None
    _raise_for_write(response, "events.update")
    return None


async def get_event(settings: Settings, access_token: str, event_id: str) -> dict[str, Any] | None:
    """Google's copy of one event (None when unknown)."""
    try:
        async with client(settings) as http:
            response = await http.get(
                f"{CALENDAR_API}/calendars/primary/events/{event_id}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError as exc:
        logger.warning("google events.get: request failed (%s)", type(exc).__name__)
        raise GoogleUnavailableError("Google did not answer, try again later") from None
    if response.status_code == 200:
        return _json(response)
    if response.status_code in (404, 410):
        return None
    _raise_for_write(response, "events.get")
    return None


async def delete_event(settings: Settings, access_token: str, event_id: str) -> None:
    """Delete the event; already deleted or unknown counts as done."""
    response = await _write(settings, access_token, "DELETE", f"/{event_id}", "events.delete")
    if response.status_code in (200, 204, 404, 410):
        return
    _raise_for_write(response, "events.delete")
