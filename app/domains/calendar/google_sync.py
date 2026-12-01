"""Importing a connected Google calendar into the local copy (`external_google` events).

A full import reads the primary calendar for the window [now - GOOGLE_IMPORT_PAST_DAYS,
now + GOOGLE_IMPORT_FUTURE_DAYS] page by page, recurring events expanded into instances:

- every page is written in its own short transaction, keyed by (owner, calendar, Google event id), so
  repeating the import - or the same page - never creates duplicates;
- Google's cursor (`nextSyncToken`) is saved only after the last page, together with removing the
  local events Google no longer returned: an interrupted import leaves the previous cursor alone and
  is simply repeated;
- events the platform itself wrote to Google (marked with `edtech_event_id`), working-location and
  birthday entries are not imported;
- Google is called with no database lock held; each write checks that the account still exists, so
  an import that races with "disconnect" cannot bring the events back.

The job queue (`calendar_google_sync_jobs`) holds at most one queued or running import per account.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import String, bindparam, delete, exists, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.config import Settings, get_settings
from app.core.errors import ValidationError
from app.core.events import emit_event
from app.db.base import CalendarEventStatus, CalendarEventType, GoogleAccountStatus, utcnow
from app.db.models import CalendarEvent, CalendarGoogleAccount, CalendarGoogleSyncJob
from app.domains.calendar import google, google_accounts, timeutil

logger = logging.getLogger("app.calendar.google_sync")

CALENDAR_ID = "primary"
EXPORT_MARK = "edtech_event_id"
NOT_IMPORTED_TYPES = frozenset({"workingLocation", "birthday"})
UNTITLED = "(без названия)"
MAX_PAGES = 400
DESCRIPTION_LIMIT = 20_000


# --------------------------------------------------------------------------- parsing


@dataclass(frozen=True, slots=True)
class ImportedEvent:
    external_event_id: str
    etag: str | None
    updated: datetime | None
    ical_uid: str | None
    title: str
    description: str | None
    start_at: datetime
    end_at: datetime
    timezone: str
    all_day: bool
    start_date: date | None
    end_date: date | None
    is_busy: bool
    meeting_url: str | None


def _rfc3339(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _zone_name(*candidates: Any) -> str | None:
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            try:
                return timeutil.zone(candidate).key
            except ValidationError:
                continue
    return None


def _meeting_url(item: dict[str, Any]) -> str | None:
    urls = [item.get("hangoutLink")]
    entry_points = ((item.get("conferenceData") or {}).get("entryPoints")) or []
    urls += [p.get("uri") for p in entry_points if isinstance(p, dict) and p.get("entryPointType") == "video"]
    for url in urls:
        if isinstance(url, str) and url.startswith("https://") and len(url) <= 2000:
            return url
    return None


def parse_event(item: dict[str, Any], calendar_zone: str) -> ImportedEvent | str:
    """The local form of a Google event, or why it is not kept: "remove" (cancelled, our own export,
    not a real event) or "skip" (unreadable)."""
    event_id = item.get("id")
    if not isinstance(event_id, str) or not event_id or len(event_id) > 1024:
        return "skip"
    private = ((item.get("extendedProperties") or {}).get("private")) or {}
    ical_uid = item.get("iCalUID")
    own_invitation = isinstance(ical_uid, str) and ical_uid.endswith(f"@{get_settings().calendar_ics_domain}")
    if (
        item.get("status") == "cancelled"
        or EXPORT_MARK in private
        # Gmail adds our e-mailed invitations to the Google calendar; the meeting is already ours
        or own_invitation
        or item.get("eventType") in NOT_IMPORTED_TYPES
    ):
        return "remove"
    start, end = item.get("start") or {}, item.get("end") or {}
    is_busy = item.get("transparency") != "transparent"
    if any(
        isinstance(a, dict) and a.get("self") and a.get("responseStatus") == "declined"
        for a in item.get("attendees") or []
    ):
        is_busy = False  # declined invitations stay visible to the owner but do not occupy time
    if "date" in start:
        try:
            first = date.fromisoformat(start["date"])
            last = date.fromisoformat(end.get("date") or start["date"])
        except TypeError, ValueError:
            return "skip"
        if last <= first:
            last = first + timeutil.ONE_DAY
        zone_name = calendar_zone
        start_at, end_at = timeutil.all_day_bounds(first, last, timeutil.zone(zone_name))
        start_date, end_date, all_day = first, last, True
    else:
        start_at, end_at = _rfc3339(start.get("dateTime")), _rfc3339(end.get("dateTime"))
        if start_at is None or end_at is None:
            return "skip"
        zone_name = _zone_name(start.get("timeZone"), calendar_zone) or calendar_zone
        start_at, end_at = start_at.astimezone(UTC), end_at.astimezone(UTC)
        if end_at <= start_at:  # a zero-length reminder: shown as one minute, never busy
            end_at, is_busy = start_at + timedelta(minutes=1), False
        start_date = end_date = None
        all_day = False
    title = " ".join(str(item.get("summary") or "").split())[:500] or UNTITLED
    description = item.get("description")
    etag, uid = item.get("etag"), item.get("iCalUID")
    return ImportedEvent(
        external_event_id=event_id,
        etag=etag[:255] if isinstance(etag, str) else None,
        updated=_rfc3339(item.get("updated")),
        ical_uid=uid[:1024] if isinstance(uid, str) else None,
        title=title,
        description=description[:DESCRIPTION_LIMIT]
        if isinstance(description, str) and description.strip()
        else None,
        start_at=start_at,
        end_at=end_at,
        timezone=zone_name,
        all_day=all_day,
        start_date=start_date,
        end_date=end_date,
        is_busy=is_busy,
        meeting_url=_meeting_url(item),
    )


# --------------------------------------------------------------------------- writing


class AccountGoneError(Exception):
    """The account was disconnected while the import was running: stop, write nothing."""


@dataclass(slots=True)
class AccountRef:
    id: uuid.UUID
    organization_id: uuid.UUID
    user_id: uuid.UUID


async def _locked_account(
    session: AsyncSession, account: AccountRef, *, exclusive: bool
) -> CalendarGoogleAccount:
    stmt = select(CalendarGoogleAccount).where(CalendarGoogleAccount.id == account.id)
    stmt = stmt.with_for_update() if exclusive else stmt.with_for_update(read=True)
    row = await session.scalar(stmt)
    if row is None or row.status != GoogleAccountStatus.active:
        raise AccountGoneError
    return row


_UPDATED_FIELDS = (
    "title",
    "description",
    "start_at",
    "end_at",
    "timezone",
    "all_day",
    "start_date",
    "end_date",
    "is_busy",
    "meeting_url",
    "external_etag",
    "external_updated_at",
    "external_ical_uid",
)


async def write_page(
    session: AsyncSession, account: AccountRef, events: list[ImportedEvent], removed_ids: list[str]
) -> int:
    """Upsert the page's events and remove the ones Google reports gone. Returns how many changed."""
    changed = 0
    if events:
        rows = [
            {
                "id": uuid.uuid4(),
                "organization_id": account.organization_id,
                "owner_id": account.user_id,
                "type": CalendarEventType.external_google,
                "status": CalendarEventStatus.confirmed,
                "title": e.title,
                "description": e.description,
                "start_at": e.start_at,
                "end_at": e.end_at,
                "timezone": e.timezone,
                "all_day": e.all_day,
                "start_date": e.start_date,
                "end_date": e.end_date,
                "is_busy": e.is_busy,
                "meeting_url": e.meeting_url,
                "external_calendar_id": CALENDAR_ID,
                "external_event_id": e.external_event_id,
                "external_etag": e.etag,
                "external_updated_at": e.updated,
                "external_ical_uid": e.ical_uid,
                "version": 1,
            }
            for e in {
                e.external_event_id: e for e in events
            }.values()  # a page never repeats an id, but be safe
        ]
        stmt = pg_insert(CalendarEvent).values(rows)
        new = stmt.excluded
        result = await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[
                    CalendarEvent.owner_id,
                    CalendarEvent.external_calendar_id,
                    CalendarEvent.external_event_id,
                ],
                index_where=CalendarEvent.external_event_id.is_not(None),
                set_={
                    **{name: getattr(new, name) for name in _UPDATED_FIELDS},
                    "status": CalendarEventStatus.confirmed,
                    "version": CalendarEvent.version + 1,
                    "updated_at": utcnow(),
                },
                # an unchanged event is not rewritten: repeating an import changes nothing
                where=or_(
                    *(
                        getattr(CalendarEvent, name).is_distinct_from(getattr(new, name))
                        for name in _UPDATED_FIELDS
                    )
                ),
            )
        )
        changed += result.rowcount or 0
    if removed_ids:
        # a cancelled recurring event takes its expanded instances ("<series id>_<start>") with it
        series = [i for i in removed_ids if "_" not in i]
        result = await session.execute(
            delete(CalendarEvent).where(
                CalendarEvent.owner_id == account.user_id,
                CalendarEvent.type == CalendarEventType.external_google,
                CalendarEvent.external_calendar_id == CALENDAR_ID,
                or_(
                    CalendarEvent.external_event_id.in_(removed_ids),
                    *(CalendarEvent.external_event_id.startswith(f"{i}_", autoescape=True) for i in series),
                ),
            )
        )
        changed += result.rowcount or 0
    return changed


# --------------------------------------------------------------------------- full import


@dataclass(slots=True)
class ImportResult:
    pages: int = 0
    imported: int = 0
    removed: int = 0
    sync_token_saved: bool = False


async def _fetch_page(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    account: AccountRef,
    **query: Any,
) -> dict[str, Any]:
    """A page with a valid token; one retry with a refreshed token if Google rejects it as expired."""
    for attempt in (1, 2):
        token = await google_accounts.access_token(sessionmaker, settings, account.user_id)
        try:
            return await google.list_events(settings, token, **query)
        except google.GoogleAuthExpiredError:
            if attempt == 2:
                raise
            await google_accounts.expire_access_token(sessionmaker, account.id)
    raise AssertionError("unreachable")


async def full_import(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    account: AccountRef,
    *,
    job_id: uuid.UUID | None = None,
) -> ImportResult:
    now = utcnow()
    window_start = now - timedelta(days=settings.google_import_past_days)
    window_end = now + timedelta(days=settings.google_import_future_days)
    result = ImportResult()
    seen: set[str] = set()
    calendar_zone: str | None = None
    page_token: str | None = None
    sync_token: str | None = None
    while True:
        body = await _fetch_page(
            sessionmaker, settings, account, time_min=window_start, time_max=window_end, page_token=page_token
        )
        if calendar_zone is None:
            calendar_zone = _zone_name(body.get("timeZone"), settings.calendar_default_timezone) or "UTC"
        events: list[ImportedEvent] = []
        removed: list[str] = []
        skipped = 0
        for item in body.get("items") or []:
            parsed = parse_event(item, calendar_zone) if isinstance(item, dict) else "skip"
            if isinstance(parsed, ImportedEvent):
                events.append(parsed)
                seen.add(parsed.external_event_id)
            elif parsed == "remove":
                removed.append(item["id"])
            else:
                skipped += 1
        if skipped:
            logger.warning("google import %s: %s unreadable events skipped", account.id, skipped)
        async with sessionmaker() as session, session.begin():
            await _locked_account(session, account, exclusive=False)
            result.imported += await write_page(session, account, events, removed)
            result.pages += 1
            if job_id is not None:  # heartbeat: the job is alive
                await session.execute(
                    update(CalendarGoogleSyncJob)
                    .where(CalendarGoogleSyncJob.id == job_id)
                    .values(pages=result.pages, imported=result.imported, updated_at=utcnow())
                )
        page_token = body.get("nextPageToken") if isinstance(body.get("nextPageToken"), str) else None
        if page_token is None:
            sync_token = body.get("nextSyncToken") if isinstance(body.get("nextSyncToken"), str) else None
            break
        if result.pages >= MAX_PAGES:
            raise google.GoogleError("The calendar is too large to import", code="GOOGLE_CALENDAR_TOO_LARGE")

    async with sessionmaker() as session, session.begin():
        row = await _locked_account(session, account, exclusive=True)
        # everything the import did not see is gone from Google (or outside the window now)
        sweep = await session.execute(
            delete(CalendarEvent).where(
                CalendarEvent.owner_id == account.user_id,
                CalendarEvent.type == CalendarEventType.external_google,
                CalendarEvent.external_event_id.is_not(None),
                ~(
                    CalendarEvent.external_event_id
                    == bindparam("seen", sorted(seen), type_=ARRAY(String)).any_()
                ),
            )
            if seen
            else delete(CalendarEvent).where(
                CalendarEvent.owner_id == account.user_id,
                CalendarEvent.type == CalendarEventType.external_google,
            )
        )
        result.removed = sweep.rowcount or 0
        row.sync_token = sync_token
        result.sync_token_saved = sync_token is not None
        row.sync_window_start, row.sync_window_end = window_start, window_end
        row.calendar_timezone = calendar_zone
        row.last_synced_at = utcnow()
        emit_event(
            session,
            "calendar.google_imported",
            aggregate_type="calendar_google_account",
            aggregate_id=account.id,
            organization_id=account.organization_id,
            payload={
                "user_id": account.user_id,
                "account_id": account.id,
                "kind": "full",
                "pages": result.pages,
                "changed": result.imported,
                "removed": result.removed,
                "events": len(seen),
            },
        )
    return result


# --------------------------------------------------------------------------- incremental sync


def _in_window(event: ImportedEvent, start: datetime, end: datetime) -> bool:
    return event.end_at > start and event.start_at < end


def _split(
    items: list[Any], calendar_zone: str, window: tuple[datetime, datetime] | None
) -> tuple[list[ImportedEvent], list[str], int]:
    """Events to keep, ids to remove, unreadable count. With a window, events that left it are removed."""
    events: list[ImportedEvent] = []
    removed: list[str] = []
    skipped = 0
    for item in items:
        parsed = parse_event(item, calendar_zone) if isinstance(item, dict) else "skip"
        if isinstance(parsed, ImportedEvent):
            if window is None or _in_window(parsed, *window):
                events.append(parsed)
            else:
                removed.append(parsed.external_event_id)  # moved out of the window: unknown from now on
        elif parsed == "remove":
            removed.append(item["id"])
        else:
            skipped += 1
    return events, removed, skipped


async def incremental_sync(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    account: AccountRef,
    *,
    sync_token: str,
    window: tuple[datetime, datetime],
    calendar_zone: str,
    job_id: uuid.UUID | None = None,
) -> ImportResult:
    """Apply what changed in Google since `sync_token`.

    Pages are applied as they come (each change is an idempotent upsert or delete), but the new cursor
    is stored only after the last page: if anything fails midway, the next run starts again from the
    old cursor and re-applies the same changes, so nothing is lost and nothing is duplicated.
    Raises GoogleSyncTokenExpiredError (410) when Google wants a full import.
    """
    result = ImportResult()
    page_token: str | None = None
    while True:
        body = await _fetch_page(
            sessionmaker, settings, account, sync_token=sync_token, page_token=page_token
        )
        events, removed, skipped = _split(body.get("items") or [], calendar_zone, window)
        if skipped:
            logger.warning("google sync %s: %s unreadable events skipped", account.id, skipped)
        async with sessionmaker() as session, session.begin():
            await _locked_account(session, account, exclusive=False)
            result.imported += await write_page(session, account, events, removed)
            result.pages += 1
            if job_id is not None:
                await session.execute(
                    update(CalendarGoogleSyncJob)
                    .where(CalendarGoogleSyncJob.id == job_id)
                    .values(pages=result.pages, imported=result.imported, updated_at=utcnow())
                )
        page_token = body.get("nextPageToken") if isinstance(body.get("nextPageToken"), str) else None
        if page_token is None:
            new_token = body.get("nextSyncToken") if isinstance(body.get("nextSyncToken"), str) else None
            break
        if result.pages >= MAX_PAGES:
            raise google.GoogleError("Too many changes to apply at once", code="GOOGLE_CALENDAR_TOO_LARGE")

    async with sessionmaker() as session, session.begin():
        row = await _locked_account(session, account, exclusive=True)
        if row.sync_token == sync_token:  # nobody moved the cursor meanwhile
            row.sync_token = new_token
            result.sync_token_saved = new_token is not None
        row.last_synced_at = utcnow()
        emit_event(
            session,
            "calendar.google_imported",
            aggregate_type="calendar_google_account",
            aggregate_id=account.id,
            organization_id=account.organization_id,
            payload={
                "user_id": account.user_id,
                "account_id": account.id,
                "kind": "incremental",
                "pages": result.pages,
                "changed": result.imported,
                "removed": 0,
            },
        )
    return result


async def sync_account(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    account: AccountRef,
    *,
    kind: str,
    job_id: uuid.UUID | None = None,
) -> tuple[str, ImportResult]:
    """Run the sync a job asked for. An incremental sync becomes a full import when there is no cursor,
    when the window has aged (GOOGLE_FULL_RESYNC_DAYS) or when Google says the cursor expired (410).
    Returns (what actually ran, result)."""
    async with sessionmaker() as session:
        row = await session.get(CalendarGoogleAccount, account.id)
        if row is None:
            raise AccountGoneError
        token, start, end, zone = (
            row.sync_token,
            row.sync_window_start,
            row.sync_window_end,
            row.calendar_timezone,
        )
    window_age_limit = timedelta(days=settings.google_import_past_days + settings.google_full_resync_days)
    fresh_window = start is not None and end is not None and utcnow() - start < window_age_limit
    if kind == "incremental" and token and fresh_window and zone:
        assert start is not None and end is not None
        try:
            result = await incremental_sync(
                sessionmaker,
                settings,
                account,
                sync_token=token,
                window=(start, end),
                calendar_zone=zone,
                job_id=job_id,
            )
            return "incremental", result
        except google.GoogleSyncTokenExpiredError:
            logger.info("google sync %s: cursor expired, full import", account.id)
            async with sessionmaker() as session, session.begin():
                row = await _locked_account(session, account, exclusive=True)
                if row.sync_token == token:
                    row.sync_token = None
            return "full_after_410", await full_import(sessionmaker, settings, account, job_id=job_id)
    return "full", await full_import(sessionmaker, settings, account, job_id=job_id)


# --------------------------------------------------------------------------- queue


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 4 ** max(attempts - 1, 0), 3600))


async def process_next_job(sessionmaker: async_sessionmaker[AsyncSession], settings: Settings) -> bool:
    """Claim one due job and run it. False when there is nothing to do.

    A waiting job of an account starts only when no job of that account is running; a running job
    whose worker went silent (GOOGLE_SYNC_STALE_SECONDS) is taken over.
    """
    now = utcnow()
    stale = now - timedelta(seconds=settings.google_sync_stale_seconds)
    running = aliased(CalendarGoogleSyncJob)
    async with sessionmaker() as session, session.begin():
        job = await session.scalar(
            select(CalendarGoogleSyncJob)
            .where(
                or_(
                    (CalendarGoogleSyncJob.status == "queued")
                    & (CalendarGoogleSyncJob.available_at <= now)
                    & ~exists().where(
                        running.account_id == CalendarGoogleSyncJob.account_id,
                        running.status == "running",
                        running.updated_at >= stale,
                    ),
                    (CalendarGoogleSyncJob.status == "running") & (CalendarGoogleSyncJob.updated_at < stale),
                )
            )
            .order_by(CalendarGoogleSyncJob.available_at, CalendarGoogleSyncJob.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return False
        if job.status == "queued":
            # a dead running job of the same account is replaced by this one
            await session.execute(
                update(CalendarGoogleSyncJob)
                .where(
                    CalendarGoogleSyncJob.account_id == job.account_id,
                    CalendarGoogleSyncJob.status == "running",
                    CalendarGoogleSyncJob.id != job.id,
                )
                .values(status="failed", error="worker_lost", finished_at=now)
            )
        job.status, job.started_at, job.updated_at = "running", now, now
        job.attempts += 1
        job_id, attempts, kind = job.id, job.attempts, job.kind
        ref = AccountRef(id=job.account_id, organization_id=job.organization_id, user_id=job.user_id)
        await session.execute(
            update(CalendarGoogleAccount)
            .where(CalendarGoogleAccount.id == ref.id)
            .values(sync_state="running")
        )

    error: str | None = None
    retry = False
    try:
        ran, result = await sync_account(sessionmaker, settings, ref, kind=kind, job_id=job_id)
        logger.info(
            "google sync %s (%s): %s pages, %s changed, %s removed",
            ref.id,
            ran,
            result.pages,
            result.imported,
            result.removed,
        )
    except AccountGoneError, google_accounts.GoogleNotConnectedError:
        return True  # disconnected meanwhile: the job went away with the account
    except google_accounts.GoogleReconnectRequiredError:
        error = "reconnect_required"
    except google.GoogleAccessLostError:
        error = "access_lost"
        async with sessionmaker() as session, session.begin():
            await google_accounts.mark_reconnect_required(session, ref.id, "access_lost")
    except google.GoogleUnavailableError:
        error, retry = "google_unavailable", True
    except google.GoogleError as exc:
        error, retry = exc.code.lower()[:64], True
    except Exception:
        logger.exception("google sync %s failed", ref.id)
        error, retry = "internal_error", True

    async with sessionmaker() as session, session.begin():
        job = await session.get(CalendarGoogleSyncJob, job_id, with_for_update=True)
        account = await session.get(CalendarGoogleAccount, ref.id, with_for_update=True)
        if job is None or account is None:
            return True
        job.finished_at = utcnow()
        waiting = await session.scalar(
            select(CalendarGoogleSyncJob.id).where(
                CalendarGoogleSyncJob.account_id == ref.id, CalendarGoogleSyncJob.status == "queued"
            )
        )
        if error is None:
            job.status, job.error = "done", None
            account.sync_state, account.sync_error = ("pending" if waiting else "idle"), None
        elif retry and attempts < settings.google_sync_max_attempts:
            if waiting:
                # a newer request is already waiting: it will do the same work, this one is closed
                job.status, job.error = "failed", error
            else:
                job.status, job.error = "queued", error
                job.available_at = utcnow() + _backoff(attempts)
            account.sync_state, account.sync_error = "pending", error
        else:
            job.status, job.error = "failed", error
            account.sync_state, account.sync_error = ("pending" if waiting else "error"), error
    return True


async def schedule_syncs(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, limit: int = 500
) -> int:
    """Safety net for lost push notifications: queue an incremental sync for every connected calendar
    that has not been synced for GOOGLE_SYNC_INTERVAL_SECONDS, and retry failed ones after
    GOOGLE_SYNC_ERROR_RETRY_SECONDS. Returns how many were queued."""
    now = utcnow()
    recent_failure = exists().where(
        CalendarGoogleSyncJob.account_id == CalendarGoogleAccount.id,
        CalendarGoogleSyncJob.finished_at > now - timedelta(seconds=settings.google_sync_error_retry_seconds),
    )
    async with sessionmaker() as session, session.begin():
        due = list(
            await session.scalars(
                select(CalendarGoogleAccount)
                .where(
                    CalendarGoogleAccount.status == GoogleAccountStatus.active,
                    or_(
                        (CalendarGoogleAccount.sync_state == "idle")
                        & or_(
                            CalendarGoogleAccount.last_synced_at.is_(None),
                            CalendarGoogleAccount.last_synced_at
                            < now - timedelta(seconds=settings.google_sync_interval_seconds),
                        ),
                        (CalendarGoogleAccount.sync_state == "error") & ~recent_failure,
                    ),
                )
                .order_by(CalendarGoogleAccount.last_synced_at.asc().nulls_first())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        for account in due:
            await google_accounts.enqueue_sync(session, account, "schedule")
    return len(due)
