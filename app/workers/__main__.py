"""`python -m app.workers` — runs the background loops (WORKER_LOOPS / WORKER_LOOPS_EXCLUDE) in one asyncio process."""

import asyncio
import logging
import signal
from collections.abc import Callable, Coroutine

from app.config import get_settings
from app.db.session import get_engine, get_sessionmaker
from app.domains.ai.pii.ner import close_ner, warm_up_ner
from app.workers import loops
from app.workers.ai import ai_agent_worker_loop
from app.workers.calendar import calendar_deadline_loop, calendar_google_sync_loop
from app.workers.erasure import account_erasure_loop
from app.workers.kb import ai_log_cleanup_loop, ai_pii_map_cleanup_loop, kb_index_worker_loop
from app.workers.memory import agent_memory_loop
from app.workers.transcription import transcription_worker_loop


def select_loops(available: list[str], include: list[str], exclude: list[str]) -> list[str]:
    """WORKER_LOOPS picks loops (empty = all), WORKER_LOOPS_EXCLUDE drops some: one image, several roles."""
    unknown = sorted(set(include + exclude) - set(available))
    if unknown:
        raise SystemExit(f"Unknown worker loops: {', '.join(unknown)}. Available: {', '.join(available)}")
    chosen = [name for name in available if (not include or name in include) and name not in exclude]
    if not chosen:
        raise SystemExit("WORKER_LOOPS / WORKER_LOOPS_EXCLUDE leave no worker loop to run")
    return chosen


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
    available: dict[str, Callable[[], Coroutine[None, None, None]]] = {
        "transcription": lambda: transcription_worker_loop(settings, stop),
        "outbox_publisher": lambda: loops.outbox_publisher_loop(sm, settings, stop),
        "analytics_consumer": lambda: loops.analytics_consumer_loop(sm, settings, stop),
        "account_erasure": lambda: account_erasure_loop(sm, settings, stop),
        "notifications_consumer": lambda: loops.notifications_consumer_loop(sm, settings, stop),
        "email": lambda: loops.email_worker_loop(sm, settings, stop),
        "in_app_notifications": lambda: loops.in_app_notifications_consumer_loop(sm, settings, stop),
        "csv_import": lambda: loops.csv_import_worker_loop(sm, settings, stop),
        "notification_cleanup": lambda: loops.notification_cleanup_loop(sm, settings, stop),
        "assignment_expiry": lambda: loops.assignment_expiry_loop(sm, settings, stop),
        "ai_agent": lambda: ai_agent_worker_loop(sm, settings, stop),
        "kb_index": lambda: kb_index_worker_loop(sm, settings, stop),
        "agent_memory": lambda: agent_memory_loop(sm, settings, stop),
        "ai_log_cleanup": lambda: ai_log_cleanup_loop(sm, settings, stop),
        "ai_pii_map_cleanup": lambda: ai_pii_map_cleanup_loop(sm, settings, stop),
        "ai_pii_ner_warmup": lambda: warm_up_ner(),
        "calendar_deadline": lambda: calendar_deadline_loop(sm, settings, stop),
        "calendar_google_sync": lambda: calendar_google_sync_loop(sm, settings, stop),
    }
    names = select_loops(list(available), settings.worker_loops, settings.worker_loops_exclude)
    tasks = [available[name]() for name in names]
    logging.getLogger("app.workers").info("starting worker loops: %s", ", ".join(names))
    try:
        await asyncio.gather(*tasks)
    finally:
        await close_ner()
        await get_engine().dispose()


if __name__ == "__main__":
    asyncio.run(main())
