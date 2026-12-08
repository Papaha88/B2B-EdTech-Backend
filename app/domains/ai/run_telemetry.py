"""Telemetry of agent runs: one `ai.request_finished` event per execution segment of a run
(from the worker picking it up until it completes, fails, is cancelled or waits for the user)."""

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.base import AIRunStatus
from app.db.models import AIRun
from app.domains.ai.request_events import emit_request_finished, outcome_from_trace
from app.domains.ai.telemetry import RequestTrace

logger = logging.getLogger("app.ai.telemetry")

SEGMENT_STATUS: dict[AIRunStatus, str] = {
    AIRunStatus.completed: "ok",
    AIRunStatus.awaiting_confirmation: "awaiting_input",
    AIRunStatus.failed: "error",
    AIRunStatus.cancelled: "cancelled",
}


def segment_queue_wait_ms(run: AIRun) -> int | None:
    """Time between (re)queueing the run and the worker claiming it; read right after the claim."""
    first_segment = run.steps == 0 and run.tool_calls_count == 0
    queued_at = run.queued_at or (run.created_at if first_segment else None)
    if queued_at is None or run.heartbeat_at is None:
        return None
    return max(0, round((run.heartbeat_at - queued_at).total_seconds() * 1000))


async def record_segment(
    sessionmaker: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    trace: RequestTrace,
    *,
    queue_wait_ms: int | None,
) -> None:
    try:
        async with sessionmaker() as session, session.begin():
            run = await session.get(AIRun, run_id)
            if run is None or run.status not in SEGMENT_STATUS:
                return
            status = SEGMENT_STATUS[run.status]
            error_kind: str | None = None
            if status == "error":
                error_kind = trace.last_error_kind or "internal"
                status = "timeout" if error_kind == "timeout" else "error"
            outcome = outcome_from_trace(
                trace,
                surface="agent",
                action_type="agent",
                conversation_id=run.conversation_id,
                run_id=run.id,
                provider_type="custom" if run.custom_provider_updated_at is not None else "default",
                model=trace.calls[0].model if trace.calls else run.model,
                status=status,
                error_kind=error_kind,
                queue_wait_ms=queue_wait_ms,
            )
            emit_request_finished(session, outcome, organization_id=run.organization_id, user_id=run.user_id)
    except Exception:
        logger.exception("Could not record telemetry of AI run %s", run_id)
