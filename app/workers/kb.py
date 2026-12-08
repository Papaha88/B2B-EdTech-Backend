"""Worker loop that keeps the knowledge index in sync with lessons, documents and assignments."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.domains.kb.indexer import process_next_job


async def kb_index_worker_loop(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    from app.workers.loops import _forever

    async def step() -> float:
        return 0 if await process_next_job(sessionmaker) else settings.worker_poll_interval

    await _forever("kb_index_worker", stop, step)


async def ai_log_cleanup_loop(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    """Hourly: delete assistant answer logs older than AI_CHAT_LOG_RETENTION_DAYS."""
    from app.domains.assistant.logs import cleanup
    from app.workers.loops import _forever

    async def step() -> float:
        await cleanup(sessionmaker, settings)
        return 3600

    await _forever("ai_log_cleanup", stop, step)


async def ai_pii_map_cleanup_loop(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    """Hourly: delete label maps of AI dialogs not used for AI_PII_MAP_TTL_DAYS."""
    from app.domains.ai.pii.store import cleanup_expired
    from app.workers.loops import _forever

    async def step() -> float:
        await cleanup_expired(sessionmaker)
        return 3600

    await _forever("ai_pii_map_cleanup", stop, step)
