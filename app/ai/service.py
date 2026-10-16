"""AI session management: create, complete, log actions, list, detail.

All write operations create their own DB sessions (called from the SSE
generator, which cannot use the request-scoped session). Read operations
(list, detail) accept a session from the controller.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import AiActionLog, AiSession
from app.events.outbox import emit_event
from app.infrastructure.db.base import utcnow
from app.infrastructure.db.engine import get_session_factory
from app.organizations.models import Plan, Subscription


async def resolve_model(*, organization_id: uuid.UUID) -> str:
    """Resolve the AI model from the org's subscription → plan → ai_model.

    Falls back to the global ``AI_MODEL`` setting.
    """
    from app.infrastructure.config import get_settings

    factory = get_session_factory()
    async with factory() as session:
        sub_result = await session.execute(
            select(Subscription).where(Subscription.organization_id == organization_id)
        )
        sub = sub_result.scalar_one_or_none()
        if sub is not None:
            plan_result = await session.execute(
                select(Plan).where(Plan.code == sub.plan_code)
            )
            plan = plan_result.scalar_one_or_none()
            if plan is not None and plan.ai_model:
                return plan.ai_model

    return get_settings().ai_model


async def create_ai_session(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    prompt: str,
    model: str,
) -> dict[str, Any]:
    """Create an AiSession record and emit ``ai.session.started`` event."""
    factory = get_session_factory()
    async with factory() as session:
        ai_session = AiSession(
            organization_id=organization_id,
            actor_id=actor_id,
            prompt=prompt,
            status="in_progress",
            model=model,
        )
        session.add(ai_session)
        await session.flush()

        await emit_event(
            session,
            event_type="ai.session.started",
            aggregate_type="ai_session",
            aggregate_id=ai_session.id,
            actor_id=actor_id,
            organization_id=organization_id,
            payload={"model": model, "prompt_length": len(prompt)},
        )
        await session.commit()

        return {
            "id": str(ai_session.id),
            "organization_id": str(organization_id),
            "status": "in_progress",
            "model": model,
        }


async def complete_ai_session(
    *,
    session_id: uuid.UUID,
    status: str,
    summary: str | None,
    error: str | None,
    total_tokens: int,
    turns: int,
    actions_count: int = 0,
) -> None:
    """Update an AiSession with the final status and emit ``ai.session.completed``."""
    factory = get_session_factory()
    async with factory() as session:
        ai_session = await session.get(AiSession, session_id)
        if ai_session is None:
            return

        ai_session.status = status
        ai_session.summary = summary
        ai_session.error = error
        ai_session.total_tokens = total_tokens
        ai_session.turns = turns
        ai_session.completed_at = utcnow()

        await emit_event(
            session,
            event_type="ai.session.completed",
            aggregate_type="ai_session",
            aggregate_id=ai_session.id,
            actor_id=ai_session.actor_id,
            organization_id=ai_session.organization_id,
            payload={
                "status": status,
                "total_tokens": total_tokens,
                "turns": turns,
                "actions_count": actions_count,
            },
        )
        await session.commit()


async def log_ai_action(
    *,
    session_id: uuid.UUID,
    organization_id: uuid.UUID,
    turn: int,
    tool_name: str,
    arguments: dict[str, Any],
    result: dict[str, Any] | None,
    error: str | None,
) -> None:
    """Append an AiActionLog entry (separate transaction)."""
    factory = get_session_factory()
    async with factory() as session:
        log = AiActionLog(
            session_id=session_id,
            organization_id=organization_id,
            turn=turn,
            tool_name=tool_name,
            arguments=arguments,
            result=result,
            error=error,
        )
        session.add(log)
        await session.commit()


# --- Read operations (use request-scoped session) ---

async def list_ai_sessions(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[AiSession], int]:
    total = (
        await session.execute(
            select(func.count())
            .select_from(AiSession)
            .where(AiSession.organization_id == organization_id)
        )
    ).scalar_one()

    result = await session.execute(
        select(AiSession)
        .where(AiSession.organization_id == organization_id)
        .order_by(AiSession.created_at.desc(), AiSession.id)
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars()), total


async def get_ai_session_detail(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    session_id: uuid.UUID,
) -> tuple[AiSession, list[AiActionLog]] | None:
    ai_session = await session.get(AiSession, session_id)
    if ai_session is None or ai_session.organization_id != organization_id:
        return None

    actions_result = await session.execute(
        select(AiActionLog)
        .where(AiActionLog.session_id == session_id)
        .order_by(AiActionLog.turn, AiActionLog.created_at)
    )
    return ai_session, list(actions_result.scalars())
