"""Answer log (`ai_chat_logs`) and user feedback.

One row per answered request: what was asked, what was answered, where the answer came from, which
provider produced it, tokens and latency, and the user's 👍/👎. Failed requests are not stored, a repeated
request (same client_message_id) does not create a second row. Texts are kept for a limited time.
"""

import re
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.errors import NotFoundError
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.db.base import utcnow
from app.db.models import AIChatLog, AIChatMessage

RATING_VALUES = {"up": 1, "down": -1}
RATING_NAMES = {1: "up", -1: "down"}

# Things that look like credentials are masked before a text is written to the log.
_SECRET = re.compile(
    r"\b(sk|pk|rk|ghp|gho|xox[abp])[-_][A-Za-z0-9_\-]{16,}"
    r"|\bBearer\s+[A-Za-z0-9._\-]{16,}"
    r"|\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"
)


def redact(text: str) -> str:
    return _SECRET.sub("[скрыто]", text or "")


def rating_name(value: int | None) -> str | None:
    return RATING_NAMES.get(value) if value is not None else None


def add_log(
    session: AsyncSession,
    *,
    user: CurrentUser,
    answer: AIChatMessage,
    prompt: str,
    provider_type: str,
    tokens_used: int,
    latency_ms: int,
    origin: str,
) -> AIChatLog:
    log = AIChatLog(
        id=uuid.uuid4(),
        organization_id=user.organization_id,
        user_id=user.id,
        thread_id=answer.thread_id,
        message_id=answer.id,
        action_type=answer.action_type,
        origin=origin,
        prompt=redact(prompt),
        response=redact(answer.content),
        is_from_kb=answer.is_from_knowledge_base,
        sources_json=list(answer.sources or []),
        provider_type=provider_type,
        tokens_used=tokens_used,
        latency_ms=latency_ms,
        rating=None,
    )
    session.add(log)
    return log


async def set_feedback(
    session: AsyncSession, user: CurrentUser, message_id: uuid.UUID, rating: str | None
) -> AIChatLog:
    """Rate an answer: "up"/"down" are stored as 1/-1; the same value again changes nothing, another
    value replaces it, null removes the rating. Only the owner of the message can rate it."""
    message = await session.scalar(
        select(AIChatMessage).where(
            AIChatMessage.id == message_id,
            AIChatMessage.organization_id == user.organization_id,
            AIChatMessage.user_id == user.id,
            AIChatMessage.role == "assistant",
        )
    )
    if message is None:
        raise NotFoundError("Message not found")
    log = await session.scalar(select(AIChatLog).where(AIChatLog.message_id == message.id).with_for_update())
    if log is None:  # an answer stored before the log existed
        question = await session.scalar(
            select(AIChatMessage.content).where(
                AIChatMessage.thread_id == message.thread_id, AIChatMessage.seq == message.seq - 1
            )
        )
        meta: dict[str, Any] = message.meta or {}
        log = add_log(
            session,
            user=user,
            answer=message,
            prompt=question or "",
            provider_type=meta.get("provider_type") or "default",
            tokens_used=int(meta.get("prompt_tokens") or 0) + int(meta.get("completion_tokens") or 0),
            latency_ms=int(meta.get("latency_ms") or 0),
            origin=meta.get("origin") or "system",
        )
    value = RATING_VALUES[rating] if rating else None
    if log.rating != value:
        log.rating = value
        await session.flush()
        emit_event(
            session,
            "ai.feedback_submitted",
            aggregate_type="ai_chat_message",
            aggregate_id=message.id,
            actor_id=user.id,
            organization_id=user.organization_id,
            payload={"message_id": message.id, "rating": value},
        )
    return log


async def cleanup(sessionmaker: async_sessionmaker[AsyncSession], settings: Settings) -> int:
    """Delete log rows older than the retention period (0 = keep forever)."""
    if settings.ai_chat_log_retention_days <= 0:
        return 0
    async with sessionmaker() as session, session.begin():
        result = await session.execute(
            delete(AIChatLog).where(
                AIChatLog.created_at < utcnow() - timedelta(days=settings.ai_chat_log_retention_days)
            )
        )
        return result.rowcount or 0
