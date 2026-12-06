"""`python -m app.workers` — runs every background loop in one asyncio process."""

import asyncio
import logging
import signal

from app.config import get_settings
from app.db.session import get_engine, get_sessionmaker
from app.workers import loops
from app.workers.ai import ai_agent_worker_loop
from app.workers.calendar import calendar_deadline_loop, calendar_google_sync_loop
from app.workers.erasure import account_erasure_loop
from app.workers.kb import ai_log_cleanup_loop, kb_index_worker_loop
from app.workers.transcription import transcription_worker_loop


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("aiokafka").setLevel(logging.WARNING)
    logging.getLogger("kafka").setLevel(logging.WARNING)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    sm = get_sessionmaker()
    tasks = [
        transcription_worker_loop(settings, stop),
        loops.outbox_publisher_loop(sm, settings, stop),
        loops.analytics_consumer_loop(sm, settings, stop),
        account_erasure_loop(sm, settings, stop),
        loops.notifications_consumer_loop(sm, settings, stop),
        loops.email_worker_loop(sm, settings, stop),
        loops.in_app_notifications_consumer_loop(sm, settings, stop),
        loops.csv_import_worker_loop(sm, settings, stop),
        loops.notification_cleanup_loop(sm, settings, stop),
        loops.assignment_expiry_loop(sm, settings, stop),
        ai_agent_worker_loop(sm, settings, stop),
        kb_index_worker_loop(sm, settings, stop),
        ai_log_cleanup_loop(sm, settings, stop),
        calendar_deadline_loop(sm, settings, stop),
        calendar_google_sync_loop(sm, settings, stop),
    ]
    logging.getLogger("app.workers").info("starting %s worker loops", len(tasks))
    try:
        await asyncio.gather(*tasks)
    finally:
        await get_engine().dispose()


if __name__ == "__main__":
    asyncio.run(main())
