"""Worker loop of the background self-update of agent rules and skills."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.domains.ai.memory_learning import process_next
from app.workers.ai import agent_llm_client


async def agent_memory_loop(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    from app.workers.loops import _forever

    llm = agent_llm_client(settings)

    async def step() -> float:
        if not settings.ai_memory_enabled or not settings.ai_api_key:
            return settings.ai_memory_poll_seconds
        return 0 if await process_next(sessionmaker, settings, llm) else settings.ai_memory_poll_seconds

    await _forever("agent_memory", stop, step)
