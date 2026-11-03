"""«Ask the methodologist»: hand an assistant answer to a human.

Rules (docs/AGENTS.md §27):

- the message must be the caller's own, finished ``lesson_qa`` answer in their
  company; anything else is a uniform 404;
- one escalation per message: repeating the request returns the existing record
  and sends nothing — the unique ``session_id`` makes this safe under races;
- at most ``AI_ESCALATIONS_PER_DAY`` per employee;
- recipient: the author of the lesson the question is about (only if that lesson
  is still readable by the asker and the author is an active colleague other than
  the asker); otherwise the company's active admins (up to
  ``AI_ESCALATION_MAX_ADMINS``). If nobody can receive it, the request is
  refused — a success is never reported for a question no one will see;
- the record and the email tasks are created in one transaction, so the API
  answers 2xx only after the server has accepted the request; SMTP delivery,
  retries and failures are handled by the email worker and shown as ``status``.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import AiEscalation, AiSession
from app.ai.qa import ESCALATABLE_ORIGINS
from app.ai.rag.access import resolve_scope
from app.api.errors import ConflictError, NotFoundError, RateLimitError
from app.audit.service import record_action
from app.events.outbox import emit_event
from app.infrastructure.config import get_settings
from app.infrastructure.db.base import utcnow
from app.lessons.models import Lesson
from app.notifications.models import EmailTask
from app.notifications.service import enqueue_email
from app.users.models import User

ORIGIN_LABELS = {
    "knowledge_base": "из материалов компании",
    "general_knowledge": "из общих знаний ИИ, не из материалов компании",
    "not_found": "ответ в материалах не найден",
    "unsure": "ИИ не уверен в ответе",
}


def _one_line(value: str, limit: int = 120) -> str:
    return " ".join(value.split())[:limit]


def _clip(value: str, limit: int) -> str:
    value = value.strip()
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def lesson_link(lesson_id: uuid.UUID) -> str:
    """Absolute link for emails (the web client is served from PUBLIC_BASE_URL)."""
    settings = get_settings()
    return settings.public_base_url.rstrip("/") + settings.ai_source_url_template.format(
        lesson_id=lesson_id
    )


async def _own_message(session: AsyncSession, user: User, message_id: uuid.UUID) -> AiSession:
    message = await session.get(AiSession, message_id)
    if (
        message is None
        or message.organization_id != user.organization_id
        or message.actor_id != user.id
        or message.action_type != "lesson_qa"
    ):
        raise NotFoundError("Message not found")
    return message


async def get_escalation(
    session: AsyncSession, *, user: User, message_id: uuid.UUID
) -> AiEscalation:
    await _own_message(session, user, message_id)
    escalation = (
        await session.execute(select(AiEscalation).where(AiEscalation.session_id == message_id))
    ).scalar_one_or_none()
    if escalation is None:
        raise NotFoundError("Escalation not found")
    return escalation


async def delivery_status(session: AsyncSession, escalation: AiEscalation) -> str:
    """``queued`` → ``sent`` (at least one recipient got the mail) or ``failed`` (none did)."""
    ids = [uuid.UUID(r["email_task_id"]) for r in escalation.recipients]
    if not ids:
        return "failed"
    statuses = set(
        (await session.execute(select(EmailTask.status).where(EmailTask.id.in_(ids)))).scalars()
    )
    if "sent" in statuses:
        return "sent"
    if "pending" in statuses:
        return "queued"
    return "failed"


async def _recipients(
    session: AsyncSession, *, user: User, lesson: Lesson | None
) -> tuple[str, list[User]]:
    if lesson is not None and lesson.created_by and lesson.created_by != user.id:
        author = await session.get(User, lesson.created_by)
        if (
            author is not None
            and author.organization_id == user.organization_id
            and author.status == "active"
            and author.email
        ):
            return "author", [author]
    admins = (
        await session.execute(
            select(User)
            .where(
                User.organization_id == user.organization_id,
                User.status == "active",
                User.role_code == "admin",
                User.id != user.id,
            )
            .order_by(User.created_at, User.id)
            .limit(get_settings().ai_escalation_max_admins)
        )
    ).scalars().all()
    return "admins", [a for a in admins if a.email]


async def escalate_message(
    session: AsyncSession, *, user: User, message_id: uuid.UUID, comment: str | None
) -> tuple[AiEscalation, bool]:
    """Create the escalation and queue the emails. Returns ``(record, created)``."""
    message = await _own_message(session, user, message_id)

    existing = (
        await session.execute(select(AiEscalation).where(AiEscalation.session_id == message_id))
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False

    origin = (message.answer_meta or {}).get("origin")
    if message.status != "completed" or not message.summary:
        raise ConflictError("The answer is not finished yet")
    if origin not in ESCALATABLE_ORIGINS:
        raise ConflictError("This reply cannot be sent to a methodologist")

    settings = get_settings()
    sent_today = (
        await session.execute(
            select(func.count())
            .select_from(AiEscalation)
            .where(
                AiEscalation.requester_id == user.id,
                AiEscalation.created_at >= utcnow() - timedelta(days=1),
            )
        )
    ).scalar_one()
    if sent_today >= settings.ai_escalations_per_day:
        raise RateLimitError("Too many questions sent to methodologists today; try again tomorrow")

    # The lesson the question is about — and only if the asker may still read it.
    scope = await resolve_scope(session, organization_id=user.organization_id, user_id=user.id)
    candidates = [message.lesson_id, *[uuid.UUID(x) for x in (message.answer_meta or {}).get("cited_lessons", [])]]
    lesson_id = next((c for c in candidates if c is not None and scope.allows(c)), None)
    lesson = await session.get(Lesson, lesson_id) if lesson_id else None
    if lesson is not None and lesson.organization_id != user.organization_id:
        lesson = None

    route, recipients = await _recipients(session, user=user, lesson=lesson)
    if not recipients:
        raise ConflictError("There is nobody to receive this question")

    clean_comment = comment.strip() if comment and comment.strip() else None
    escalation = AiEscalation(
        organization_id=user.organization_id,
        session_id=message.id,
        requester_id=user.id,
        lesson_id=lesson.id if lesson else None,
        lesson_title=scope.titles.get(lesson.id) if lesson else None,
        route=route,
        recipients=[],
        question=message.prompt,
        ai_answer=message.summary,
        origin=origin,
        comment=clean_comment,
    )
    try:
        async with session.begin_nested():  # a concurrent duplicate loses the unique constraint
            session.add(escalation)
            await session.flush()
    except IntegrityError:
        existing = (
            await session.execute(select(AiEscalation).where(AiEscalation.session_id == message_id))
        ).scalar_one()
        return existing, False

    employee_name = _one_line(f"{user.first_name} {user.last_name}")
    payload_base: dict[str, Any] = {
        "employee_name": employee_name,
        "lesson_title": _one_line(escalation.lesson_title or "—", 255),
        "lesson_url": lesson_link(lesson.id) if lesson else "—",
        "question": _clip(message.prompt, 2000),
        "ai_answer": _clip(message.summary, 3000),
        "comment": _clip(clean_comment, 1000) if clean_comment else "—",
        "origin_label": ORIGIN_LABELS.get(origin, "—"),
    }
    queued = []
    for recipient in recipients:
        task = await enqueue_email(
            session,
            recipient_email=recipient.email,
            template="ai_escalation",
            payload=dict(payload_base),
            organization_id=user.organization_id,
        )
        queued.append({"user_id": str(recipient.id), "email_task_id": str(task.id)})
    escalation.recipients = queued
    await session.flush()

    details = {
        "session_id": str(message.id),
        "lesson_id": str(lesson.id) if lesson else None,
        "route": route,
        "recipients": len(queued),
        "origin": origin,
    }
    await emit_event(
        session,
        event_type="ai.escalation.created",
        aggregate_type="ai_escalation",
        aggregate_id=escalation.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        payload=details,
    )
    await record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="ai.escalation.created",
        target_type="ai_escalation",
        target_id=escalation.id,
        metadata=details,
    )
    return escalation, True


async def list_escalations(
    session: AsyncSession, *, user: User, limit: int, offset: int
) -> tuple[list[tuple[AiEscalation, str]], int]:
    """The question journal: admins see the company's, everyone else their own."""
    conditions = [AiEscalation.organization_id == user.organization_id]
    if user.role_code != "admin":
        conditions.append(AiEscalation.requester_id == user.id)
    total = (
        await session.execute(select(func.count()).select_from(AiEscalation).where(*conditions))
    ).scalar_one()
    rows = (
        await session.execute(
            select(AiEscalation, User.first_name, User.last_name)
            .outerjoin(User, User.id == AiEscalation.requester_id)
            .where(*conditions)
            .order_by(AiEscalation.created_at.desc(), AiEscalation.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    items = [
        (esc, " ".join(p for p in (first, last) if p) or "—") for esc, first, last in rows
    ]
    return items, total
