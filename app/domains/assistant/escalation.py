""" "Ask the methodologist": forward an assistant answer to a human (journal + email + in-app notice).

Recipient: the author of the lesson the question is about, if they are an active user of the same company;
otherwise (no lesson, no author, author left or blocked, lesson of another company) every active admin
of the asker's company. Nothing is ever sent outside the asker's company.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import NotFoundError, RateLimitedError, field_error
from app.core.events import emit_event
from app.core.permissions import CurrentUser
from app.db.base import UserStatus, utcnow
from app.db.models import AIChatMessage, AIEscalation, Lesson, User
from app.domains.assistant.knowledge import access_scope
from app.domains.notifications.email import enqueue_email

MAX_QUOTED_CHARS = 6000


@dataclass(slots=True)
class EscalationResult:
    escalation: AIEscalation
    duplicate: bool


def _one_line(value: str) -> str:
    return " ".join((value or "").split())


async def _recipients(
    session: AsyncSession, user: CurrentUser, lesson: Lesson | None
) -> tuple[list[User], str]:
    if lesson is not None and lesson.created_by and lesson.organization_id == user.organization_id:
        author = await session.scalar(
            select(User).where(
                User.id == lesson.created_by,
                User.organization_id == user.organization_id,
                User.status == UserStatus.active,
            )
        )
        if author is not None:
            return [author], "lesson_author"
    admins = list(
        await session.scalars(
            select(User)
            .where(
                User.organization_id == user.organization_id,
                User.role_code == "admin",
                User.status == UserStatus.active,
            )
            .order_by(User.created_at, User.id)
        )
    )
    others = [a for a in admins if a.id != user.id]
    return (others or admins), "admins"


async def escalate(
    session: AsyncSession, user: CurrentUser, message_id: uuid.UUID, comment: str | None
) -> EscalationResult:
    settings = get_settings()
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
    existing = await session.scalar(select(AIEscalation).where(AIEscalation.message_id == message.id))
    if existing is not None:
        return EscalationResult(existing, duplicate=True)

    recent = await session.scalar(
        select(func.count())
        .select_from(AIEscalation)
        .where(AIEscalation.user_id == user.id, AIEscalation.created_at > utcnow() - timedelta(hours=1))
    )
    if (recent or 0) >= settings.ai_escalation_max_per_hour:
        raise RateLimitedError(
            "Слишком много вопросов методологу за последний час. Попробуйте позже.",
            code="ESCALATION_LIMIT",
            errors=[field_error(None, "ESCALATION_LIMIT")],
        )

    question = await session.scalar(
        select(AIChatMessage.content)
        .where(
            AIChatMessage.thread_id == message.thread_id,
            AIChatMessage.seq < message.seq,
            AIChatMessage.role == "user",
        )
        .order_by(AIChatMessage.seq.desc())
        .limit(1)
    )
    # The lesson is attached only if the asker may still see it right now.
    candidates = [
        (message.context or {}).get("lesson_id"),
        *[s.get("lesson_id") for s in message.sources or []],
    ]
    scope = await access_scope(session, user)
    lesson: Lesson | None = None
    for raw in candidates:
        try:
            lesson_id = uuid.UUID(str(raw))
        except TypeError, ValueError:
            continue
        if lesson_id in scope:
            lesson = await session.get(Lesson, lesson_id)
            if lesson is not None:
                break

    recipients, route = await _recipients(session, user, lesson)
    comment = (comment or "").strip() or None
    escalation_id = uuid.uuid4()
    # ON CONFLICT: two simultaneous clicks on the button still produce one escalation and one email
    inserted = await session.scalar(
        insert(AIEscalation)
        .values(
            id=escalation_id,
            organization_id=user.organization_id,
            user_id=user.id,
            thread_id=message.thread_id,
            message_id=message.id,
            lesson_id=lesson.id if lesson else None,
            question=(question or "")[:MAX_QUOTED_CHARS],
            answer=message.content[:MAX_QUOTED_CHARS],
            comment=comment,
            route=route,
            recipient_ids=[str(r.id) for r in recipients],
            email_task_ids=[],
        )
        .on_conflict_do_nothing(index_elements=["message_id"])
        .returning(AIEscalation.id)
    )
    escalation = await session.scalar(select(AIEscalation).where(AIEscalation.message_id == message.id))
    assert escalation is not None
    if inserted is None:
        return EscalationResult(escalation, duplicate=True)

    base = settings.public_base_url.rstrip("/")
    task_ids = []
    for recipient in recipients:
        task = await enqueue_email(
            session,
            recipient=recipient.email,
            template="ai_escalation",
            values={
                "employee_name": _one_line(f"{user.first_name} {user.last_name}") or user.email,
                "employee_email": user.email,
                "lesson_title": _one_line(lesson.title) if lesson else "— (вопрос не привязан к уроку)",
                "lesson_url": f"{base}/lessons/{lesson.id}" if lesson else "—",
                "question": escalation.question or "—",
                "answer": escalation.answer,
                "comment": comment or "—",
            },
            organization_id=user.organization_id,
            actor_id=user.id,
        )
        task_ids.append(str(task.id))
    escalation.email_task_ids = task_ids
    await session.flush()
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="ai.escalation_created",
        target_type="ai_chat_message",
        target_id=message.id,
        metadata={"escalation_id": escalation.id, "lesson_id": escalation.lesson_id, "route": route},
    )
    emit_event(
        session,
        "ai.escalation_created",
        aggregate_type="ai_escalation",
        aggregate_id=escalation.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        payload={
            "escalation_id": escalation.id,
            "message_id": message.id,
            "lesson_id": escalation.lesson_id,
            "route": route,
            "recipient_ids": [r.id for r in recipients],
        },
    )
    return EscalationResult(escalation, duplicate=False)
