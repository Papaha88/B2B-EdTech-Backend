"""AI session management: create, complete, log actions, list, detail.

All write operations create their own DB sessions (called from the SSE
generator, which cannot use the request-scoped session). Read operations
(list, detail) accept a session from the controller.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import AiActionLog, AiSession
from app.ai.scenarios import ADMIN_ACTIONS, Exchange
from app.api.errors import NotFoundError
from app.audit.service import record_action
from app.events.outbox import emit_event
from app.infrastructure.db.base import utcnow
from app.infrastructure.db.engine import get_session_factory
from app.organizations.models import Plan, Subscription


async def resolve_model(
    *, organization_id: uuid.UUID, requested: str | None = None
) -> str:
    """Resolve the AI model.

    Priority: explicitly ``requested`` model → org's subscription → plan →
    ``ai_model`` → global ``AI_MODEL`` setting. A plan model that is no
    longer in ``AI_AVAILABLE_MODELS`` is ignored.
    """
    from app.infrastructure.config import get_settings

    if requested:
        return requested

    available = get_settings().ai_available_models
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
            if plan is not None and plan.ai_model in available:
                return plan.ai_model

    return get_settings().ai_model


async def create_ai_session(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    prompt: str,
    model: str,
    attachments: list[dict[str, Any]] | None = None,
    action_type: str = "agent",
    lesson_id: uuid.UUID | None = None,
    conversation_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Create an AiSession record, audit it and emit ``ai.session.started``.

    ``attachments`` is metadata only (``name``, ``kind``, ``size_bytes``):
    sending files to the external LLM is a data egress that must be traceable.
    """
    attachments = attachments or []
    factory = get_session_factory()
    async with factory() as session:
        ai_session = AiSession(
            organization_id=organization_id,
            actor_id=actor_id,
            prompt=prompt,
            status="in_progress",
            model=model,
            action_type=action_type,
            lesson_id=lesson_id,
            conversation_id=conversation_id,
        )
        session.add(ai_session)
        await session.flush()
        if ai_session.conversation_id is None:
            ai_session.conversation_id = ai_session.id  # first message of a new thread

        await emit_event(
            session,
            event_type="ai.session.started",
            aggregate_type="ai_session",
            aggregate_id=ai_session.id,
            actor_id=actor_id,
            organization_id=organization_id,
            payload={
                "model": model,
                "action_type": action_type,
                "prompt_length": len(prompt),
                "attachments_count": len(attachments),
                "attachments": attachments,
            },
        )
        await record_action(
            session,
            organization_id=organization_id,
            actor_id=actor_id,
            action="ai.session.started",
            target_type="ai_session",
            target_id=ai_session.id,
            metadata={"model": model, "action_type": action_type, "attachments": attachments},
        )
        await session.commit()

        return {
            "id": str(ai_session.id),
            "organization_id": str(organization_id),
            "status": "in_progress",
            "model": model,
            "action_type": action_type,
            "conversation_id": str(ai_session.conversation_id),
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
    state: dict[str, Any] | None = None,
    sources: list[str] | None = None,
    answer_meta: dict[str, Any] | None = None,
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
        if state is not None:
            ai_session.state = state
        if sources is not None:
            ai_session.sources = sources
        if answer_meta is not None:
            ai_session.answer_meta = answer_meta
        origin = (answer_meta or {}).get("origin")

        await emit_event(
            session,
            event_type="ai.session.completed",
            aggregate_type="ai_session",
            aggregate_id=ai_session.id,
            actor_id=ai_session.actor_id,
            organization_id=ai_session.organization_id,
            payload={
                "status": status,
                "action_type": ai_session.action_type,
                "total_tokens": total_tokens,
                "turns": turns,
                "actions_count": actions_count,
                # What was shown to the external model (ids only), for traceability.
                "source_lessons": sources or [],
                "origin": origin,
            },
        )
        await record_action(
            session,
            organization_id=ai_session.organization_id,
            actor_id=ai_session.actor_id,
            action="ai.session.completed",
            target_type="ai_session",
            target_id=ai_session.id,
            metadata={
                "status": status,
                "action_type": ai_session.action_type,
                "total_tokens": total_tokens,
                "turns": turns,
                "actions_count": actions_count,
                "source_lessons": sources or [],
                "origin": origin,
            },
        )
        if status == "completed" and state and state.get("finished"):
            # The employee answered the last practice question (once per training).
            practice = {
                "lesson_id": state.get("lesson_id"),
                "questions": len(state.get("questions", [])),
            }
            await emit_event(
                session,
                event_type="ai.practice.completed",
                aggregate_type="ai_session",
                aggregate_id=ai_session.id,
                actor_id=ai_session.actor_id,
                organization_id=ai_session.organization_id,
                payload={"conversation_id": str(ai_session.conversation_id), **practice},
            )
            await record_action(
                session,
                organization_id=ai_session.organization_id,
                actor_id=ai_session.actor_id,
                action="ai.practice.completed",
                target_type="ai_session",
                target_id=ai_session.id,
                metadata=practice,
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

def _visible_to(*, viewer_id: uuid.UUID, viewer_is_admin: bool):
    """Sessions a user may read.

    Everyone sees their own. Admins also see admin-direction sessions of the
    organization — but never employees' learning chats (questions about lessons,
    practice answers), which stay private to their author.
    """
    own = AiSession.actor_id == viewer_id
    if not viewer_is_admin:
        return own
    return or_(own, AiSession.action_type.in_([a.value for a in ADMIN_ACTIONS]))


async def list_ai_sessions(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    viewer_id: uuid.UUID,
    viewer_is_admin: bool,
    limit: int,
    offset: int,
) -> tuple[list[AiSession], int]:
    where = and_(
        AiSession.organization_id == organization_id,
        _visible_to(viewer_id=viewer_id, viewer_is_admin=viewer_is_admin),
    )
    total = (
        await session.execute(select(func.count()).select_from(AiSession).where(where))
    ).scalar_one()

    result = await session.execute(
        select(AiSession)
        .where(where)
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
    viewer_id: uuid.UUID,
    viewer_is_admin: bool,
) -> tuple[AiSession, list[AiActionLog]] | None:
    ai_session = (
        await session.execute(
            select(AiSession).where(
                AiSession.id == session_id,
                AiSession.organization_id == organization_id,
                _visible_to(viewer_id=viewer_id, viewer_is_admin=viewer_is_admin),
            )
        )
    ).scalar_one_or_none()
    if ai_session is None:
        return None

    actions_result = await session.execute(
        select(AiActionLog)
        .where(AiActionLog.session_id == session_id)
        .order_by(AiActionLog.turn, AiActionLog.created_at)
    )
    return ai_session, list(actions_result.scalars())


async def load_conversation(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    conversation_id: uuid.UUID,
    action_type: str,
    history_turns: int,
) -> tuple[list[Exchange], dict[str, Any] | None]:
    """Replay data of a conversation: ``(history, state)``.

    Only the author's own conversation of the same scenario is visible; anything
    else is a uniform 404. History is the finished exchanges (prompt, final
    assistant text), oldest first. State is the one saved by the latest message
    that saved any — a message that never finished leaves it untouched.
    """
    result = await session.execute(
        select(AiSession)
        .where(
            AiSession.conversation_id == conversation_id,
            AiSession.organization_id == organization_id,
            AiSession.actor_id == actor_id,
            AiSession.action_type == action_type,
        )
        .order_by(AiSession.created_at.desc(), AiSession.id)
        .limit(50)
    )
    rows = list(result.scalars())
    if not rows:
        raise NotFoundError("Conversation not found")

    state = next((r.state for r in rows if r.state is not None), None)
    exchanges = [
        Exchange(r.prompt, r.summary, r.sources, (r.answer_meta or {}).get("origin"))
        for r in rows
        if r.status == "completed" and r.summary and r.prompt.strip()
    ]
    exchanges.reverse()
    return exchanges[-history_turns:], state
