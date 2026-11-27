"""Worker loop of the corporate calendar."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.domains.calendar import google_export, google_sync, meet
from app.domains.calendar import mail as calendar_mail
from app.domains.calendar.google_accounts import purge_states
from app.domains.calendar.learning import reconcile_deadlines


async def calendar_deadline_loop(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    """Keep lesson deadlines in line with assignments (missing, moved, renamed, no longer due)."""
    from app.workers.loops import _forever

    batch = 500

    async def step() -> float:
        fixed = await reconcile_deadlines(sessionmaker, settings, limit=batch)
        await calendar_mail.schedule_reminders(sessionmaker, settings)
        await purge_states(sessionmaker)  # used and expired Google connection attempts
        return 0 if fixed >= batch else settings.calendar_deadline_reconcile_seconds

    await _forever("calendar_deadlines", stop, step)


async def calendar_google_sync_loop(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    """Import connected Google calendars (one job at a time, retries with backoff)."""
    from app.workers.loops import _forever

    last_schedule = 0.0

    async def step() -> float:
        nonlocal last_schedule
        loop = asyncio.get_running_loop()
        if loop.time() - last_schedule >= 60:  # the safety net for lost push notifications
            await google_sync.schedule_syncs(sessionmaker, settings)
            last_schedule = loop.time()
        busy = await google_sync.process_next_job(sessionmaker, settings)
        exported = await google_export.process_exports(sessionmaker, settings)
        exported += await meet.poll(sessionmaker, settings)
        return 0 if busy or exported else settings.worker_poll_interval

    await _forever("calendar_google_sync", stop, step)
