"""The `ai.request_finished` domain event: one record per AI request, the source of AI analytics."""

import asyncio
import logging
import uuid

import msgspec
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.events import emit_event
from app.domains.ai.telemetry import LLMCallRecord, RequestTrace

logger = logging.getLogger("app.ai.telemetry")

REQUEST_FINISHED = "ai.request_finished"


class RequestOutcome(msgspec.Struct, kw_only=True):
    request_id: uuid.UUID
    surface: str
    action_type: str
    conversation_id: uuid.UUID | None
    message_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    provider_type: str
    model: str
    status: str
    error_kind: str | None = None
    latency_ms: int
    ttft_ms: int | None
    queue_wait_ms: int | None = None
    llm_calls: int
    tool_calls: int
    prompt_tokens: int
    completion_tokens: int
    is_from_kb: bool | None = None
    origin: str | None = None
    calls: list[LLMCallRecord]


def outcome_from_trace(
    trace: RequestTrace,
    *,
    latency_ms: int | None = None,
    request_id: uuid.UUID | None = None,
    surface: str,
    action_type: str,
    conversation_id: uuid.UUID | None,
    provider_type: str,
    model: str,
    status: str,
    error_kind: str | None = None,
    message_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    queue_wait_ms: int | None = None,
    is_from_kb: bool | None = None,
    origin: str | None = None,
) -> RequestOutcome:
    return RequestOutcome(
        request_id=request_id or uuid.uuid4(),
        surface=surface,
        action_type=action_type,
        conversation_id=conversation_id,
        message_id=message_id,
        run_id=run_id,
        provider_type=provider_type,
        model=model,
        status=status,
        error_kind=error_kind,
        latency_ms=trace.elapsed_ms() if latency_ms is None else latency_ms,
        ttft_ms=trace.ttft_ms,
        queue_wait_ms=queue_wait_ms,
        llm_calls=len(trace.calls),
        tool_calls=trace.tool_calls,
        prompt_tokens=trace.prompt_tokens,
        completion_tokens=trace.completion_tokens,
        is_from_kb=is_from_kb,
        origin=origin,
        calls=list(trace.calls),
    )


def emit_request_finished(
    session: AsyncSession,
    outcome: RequestOutcome,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    emit_event(
        session,
        REQUEST_FINISHED,
        aggregate_type="ai_request",
        aggregate_id=outcome.request_id,
        actor_id=user_id,
        organization_id=organization_id,
        payload=msgspec.to_builtins(outcome),
    )


async def _store(
    sessionmaker: async_sessionmaker[AsyncSession],
    outcome: RequestOutcome,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    try:
        async with sessionmaker() as session, session.begin():
            emit_request_finished(session, outcome, organization_id=organization_id, user_id=user_id)
    except Exception:
        logger.exception("Could not record AI request %s", outcome.request_id)


async def record_detached(
    sessionmaker: async_sessionmaker[AsyncSession],
    outcome: RequestOutcome,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Store the event in its own transaction: the request's transaction is being rolled back or is gone.
    Shielded so that a cancelled request is still recorded."""
    await asyncio.shield(_store(sessionmaker, outcome, organization_id, user_id))
