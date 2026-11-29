"""Worker loop that executes admin AI agent runs."""

import asyncio
import logging
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import AIRunStatus, utcnow
from app.db.models import AIRun
from app.domains.ai.llm import OpenAICompatibleClient
from app.domains.ai.runtime import AgentDeps, execute_run, fail_run, publish_messages, publish_run
from app.domains.ai.stream import get_event_bus
from app.domains.ai.tools import ApiGateway

logger = logging.getLogger("app.workers.ai")


async def claim_next_run(sessionmaker: async_sessionmaker[AsyncSession]) -> uuid.UUID | None:
    async with sessionmaker() as session, session.begin():
        run = await session.scalar(
            select(AIRun)
            .where(AIRun.status == AIRunStatus.queued)
            .order_by(AIRun.created_at, AIRun.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if run is None:
            return None
        now = utcnow()
        run.status = AIRunStatus.running
        run.started_at = run.started_at or now
        run.heartbeat_at = now
        return run.id


async def fail_stale_runs(sessionmaker: async_sessionmaker[AsyncSession], settings: Settings) -> int:
    """Runs whose executor died are failed (not retried: their actions may already be applied)."""
    threshold = utcnow() - timedelta(seconds=settings.ai_run_stale_after_seconds)
    failed = []
    async with sessionmaker() as session, session.begin():
        stale = list(
            await session.scalars(
                select(AIRun)
                .where(AIRun.status == AIRunStatus.running, AIRun.heartbeat_at < threshold)
                .with_for_update(skip_locked=True)
            )
        )
        for run in stale:
            messages = await fail_run(
                session, run, "Run was interrupted", visible_message="Выполнение запроса было прервано."
            )
            failed.append((run, messages))
    bus = get_event_bus()
    for run, messages in failed:
        await publish_messages(bus, run.id, messages)
        await publish_run(bus, run, "run_failed", error="Run was interrupted")
    return len(failed)


async def _fail_interrupted(sessionmaker: async_sessionmaker[AsyncSession], run_ids: list[uuid.UUID]) -> None:
    failed = []
    async with sessionmaker() as session, session.begin():
        for run_id in run_ids:
            run = await session.get(AIRun, run_id, with_for_update=True)
            if run is not None and run.status == AIRunStatus.running:
                messages = await fail_run(
                    session,
                    run,
                    "Worker stopped",
                    visible_message="Выполнение запроса прервано перезапуском сервиса.",
                )
                failed.append((run, messages))
    bus = get_event_bus()
    for run, messages in failed:
        await publish_messages(bus, run.id, messages)
        await publish_run(bus, run, "run_failed", error="Worker stopped")


async def ai_agent_worker_loop(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    if not settings.ai_api_key:
        logger.info("AI_API_KEY is not set: the AI agent worker is disabled")
        return
    from app.main import create_app  # the agent calls the API in-process with the admin's token
    from app.workers.loops import _forever

    app = create_app(settings)
    running: dict[asyncio.Task[None], uuid.UUID] = {}
    async with app.lifespan():
        gateway = ApiGateway(app)
        deps = AgentDeps(sessionmaker, OpenAICompatibleClient(settings), gateway, settings, get_event_bus())
        last_stale_check = 0.0
        loop = asyncio.get_running_loop()

        async def step() -> float:
            nonlocal last_stale_check
            if loop.time() - last_stale_check > 60:
                last_stale_check = loop.time()
                if failed := await fail_stale_runs(sessionmaker, settings):
                    logger.warning("failed %s stale AI runs", failed)
            started = 0
            while len(running) < settings.ai_max_concurrent_runs:
                run_id = await claim_next_run(sessionmaker)
                if run_id is None:
                    break
                task = asyncio.create_task(execute_run(deps, run_id), name=f"ai-run-{run_id}")
                running[task] = run_id
                task.add_done_callback(lambda t: running.pop(t, None))
                started += 1
            return 0.2 if started else min(1.0, settings.worker_poll_interval)

        try:
            await _forever("ai_agent", stop, step)
        finally:
            interrupted = list(running.values())
            for task in list(running):
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            if interrupted:
                await _fail_interrupted(sessionmaker, interrupted)
            await gateway.aclose()
