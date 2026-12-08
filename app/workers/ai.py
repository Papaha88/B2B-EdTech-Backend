"""Worker loop that executes admin AI agent runs."""

import asyncio
import logging
import time
import uuid
from datetime import timedelta

import msgspec
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import AIRunStatus, utcnow
from app.db.models import AIRun
from app.domains.ai.catalog import get_catalog
from app.domains.ai.llm import LLMEmptyResponseError, OpenAICompatibleClient
from app.domains.ai.pii.guard import pii_exempt
from app.domains.ai.runtime import AgentDeps, execute_run, fail_run, publish_messages, publish_run
from app.domains.ai.stream import get_event_bus
from app.domains.ai.tools import ApiGateway

logger = logging.getLogger("app.workers.ai")

RUN_INTERRUPTED = "Выполнение запроса было прервано. Попробуйте ещё раз."
WORKER_STOPPED = "Выполнение запроса прервано перезапуском сервиса. Попробуйте ещё раз."

WARMUP_MAX_TOKENS = 8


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
            logger.warning("AI run %s has no heartbeat: failing it", run.id)
            messages = await fail_run(session, run, RUN_INTERRUPTED, visible_message=RUN_INTERRUPTED)
            failed.append((run, messages))
    bus = get_event_bus()
    for run, messages in failed:
        await publish_messages(bus, run.id, messages)
        await publish_run(bus, run, "run_failed", error=RUN_INTERRUPTED)
    return len(failed)


async def _fail_interrupted(sessionmaker: async_sessionmaker[AsyncSession], run_ids: list[uuid.UUID]) -> None:
    failed = []
    async with sessionmaker() as session, session.begin():
        for run_id in run_ids:
            run = await session.get(AIRun, run_id, with_for_update=True)
            if run is not None and run.status == AIRunStatus.running:
                logger.warning("AI run %s outlived the worker drain window: failing it", run_id)
                messages = await fail_run(session, run, WORKER_STOPPED, visible_message=WORKER_STOPPED)
                failed.append((run, messages))
    bus = get_event_bus()
    for run, messages in failed:
        await publish_messages(bus, run.id, messages)
        await publish_run(bus, run, "run_failed", error=WORKER_STOPPED)


def agent_llm_client(settings: Settings) -> OpenAICompatibleClient:
    """No silent SDK retries: a silent provider fails fast with a clear message, the user retries."""
    return OpenAICompatibleClient(
        settings,
        max_retries=0,
        first_token_timeout=settings.ai_first_token_timeout_seconds,
        idle_timeout=settings.ai_stream_idle_timeout_seconds,
    )


async def warm_up(deps: AgentDeps) -> bool:
    """Build the API catalog off the event loop and send one tiny request to the default model."""
    started = time.monotonic()
    try:
        await asyncio.to_thread(deps.gateway.catalog_text)
        model = get_catalog().get(None)
        with pii_exempt():
            await deps.llm.complete(
                model=msgspec.structs.replace(model, max_output_tokens=WARMUP_MAX_TOKENS, stream_usage=False),
                messages=[{"role": "user", "content": "ping"}],
                tools=[],
            )
    except LLMEmptyResponseError:
        pass
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("AI warm-up failed: %s", exc)
        return False
    logger.info("AI warm-up done in %.1fs (model %s)", time.monotonic() - started, model.id)
    return True


async def _wait_for_work(deps: AgentDeps, max_wait: float) -> None:
    try:
        await deps.bus.wait_queued(max_wait)
    except Exception as exc:
        logger.warning("AI queue wake-up channel failed, polling instead: %s", exc)
        await asyncio.sleep(max_wait)


async def _drain(running: dict[asyncio.Task[None], uuid.UUID], seconds: float) -> list[uuid.UUID]:
    """Let in-flight runs finish within `seconds`; cancel and return the ids of the rest."""
    if running and seconds > 0:
        logger.info("waiting up to %ss for %s AI runs to finish", seconds, len(running))
        await asyncio.wait(list(running), timeout=seconds)
    interrupted = [run_id for task, run_id in running.items() if not task.done()]
    for task in list(running):
        task.cancel()
    await asyncio.gather(*running, return_exceptions=True)
    return interrupted


async def ai_agent_worker_loop(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    from app.main import create_app  # the agent calls the API in-process with the admin's token
    from app.workers.loops import _forever

    app = create_app(settings)
    running: dict[asyncio.Task[None], uuid.UUID] = {}
    async with app.lifespan():
        gateway = ApiGateway(app)
        deps = AgentDeps(sessionmaker, agent_llm_client(settings), gateway, settings, get_event_bus())
        loop = asyncio.get_running_loop()
        last_stale_check = 0.0
        last_activity = loop.time()
        poll = min(1.0, settings.worker_poll_interval)
        warmup: asyncio.Task[bool] | None = None
        if settings.ai_api_key:
            warmup = asyncio.create_task(warm_up(deps), name="ai-warm-up")

        async def step() -> float:
            nonlocal last_stale_check, last_activity, warmup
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
            if running or started:
                last_activity = loop.time()
            if started:
                return 0
            if len(running) >= settings.ai_max_concurrent_runs:
                await asyncio.wait(list(running), timeout=poll, return_when=asyncio.FIRST_COMPLETED)
                return 0
            idle = settings.ai_warmup_idle_seconds
            if (
                idle
                and not running
                and warmup is not None
                and warmup.done()
                and loop.time() - last_activity > idle
            ):
                warmup = asyncio.create_task(warm_up(deps), name="ai-warm-up")
                last_activity = loop.time()
            await _wait_for_work(deps, poll)
            return 0

        try:
            await _forever("ai_agent", stop, step)
        finally:
            if warmup is not None:
                warmup.cancel()
                await asyncio.gather(warmup, return_exceptions=True)
            interrupted = await _drain(running, settings.ai_worker_drain_seconds)
            if interrupted:
                await _fail_interrupted(sessionmaker, interrupted)
            await gateway.aclose()
