"""In-app notification rules: domain event -> notification rows (idempotent per (event_id, user_id))."""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import UserStatus
from app.db.models import Course, Lesson, Notification, User
from app.domains.analytics.achievements import award_achievements

logger = logging.getLogger("app.notifications.rules")

Recipients = Callable[[AsyncSession, dict[str, Any]], Awaitable[list[uuid.UUID]]]


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


async def _org_user(
    session: AsyncSession, org_id: uuid.UUID | None, user_id: uuid.UUID | None
) -> list[uuid.UUID]:
    if not org_id or not user_id:
        return []
    found = await session.scalar(
        select(User.id).where(
            User.id == user_id, User.organization_id == org_id, User.status == UserStatus.active
        )
    )
    return [found] if found else []


def payload_employee(key: str = "employee_id") -> Recipients:
    async def resolve(session: AsyncSession, env: dict[str, Any]) -> list[uuid.UUID]:
        return await _org_user(
            session, _uuid(env.get("organization_id")), _uuid((env.get("payload") or {}).get(key))
        )

    return resolve


def payload_users(key: str) -> Recipients:
    """Several recipients listed in the payload; only active users of the event's organization are kept."""

    async def resolve(session: AsyncSession, env: dict[str, Any]) -> list[uuid.UUID]:
        org_id = _uuid(env.get("organization_id"))
        ids = [i for i in (_uuid(v) for v in (env.get("payload") or {}).get(key) or []) if i]
        if not org_id or not ids:
            return []
        return list(
            await session.scalars(
                select(User.id).where(
                    User.id.in_(ids), User.organization_id == org_id, User.status == UserStatus.active
                )
            )
        )

    return resolve


async def actor(session: AsyncSession, env: dict[str, Any]) -> list[uuid.UUID]:
    return await _org_user(session, _uuid(env.get("organization_id")), _uuid(env.get("actor_id")))


async def admins(session: AsyncSession, env: dict[str, Any]) -> list[uuid.UUID]:
    org_id = _uuid(env.get("organization_id"))
    if not org_id:
        return []
    return list(
        await session.scalars(
            select(User.id).where(
                User.organization_id == org_id, User.role_code == "admin", User.status == UserStatus.active
            )
        )
    )


@dataclass(frozen=True, slots=True)
class Rule:
    type: str
    recipients: Recipients
    title: str
    body: str


RULES: dict[str, Rule] = {
    "assignment.created": Rule(
        "lesson_assigned", payload_employee(), "Назначен новый урок", "Вам назначен урок «{lesson_title}»"
    ),
    "assignment.revoked": Rule(
        "lesson_unassigned",
        payload_employee(),
        "Назначение отменено",
        "Назначение урока «{lesson_title}» отменено",
    ),
    "attempt.completed": Rule(
        "lesson_completed", actor, "Урок пройден", "«{lesson_title}» — оценка: {score_percent}%"
    ),
    "achievement.earned": Rule(
        "achievement_earned", payload_employee(), "Новое достижение!", "Получено достижение «{level_title}»"
    ),
    "user.activated": Rule(
        "account_activated", actor, "Аккаунт активирован", "Добро пожаловать! Ваш аккаунт активирован."
    ),
    "user.department_changed": Rule(
        "department_changed", payload_employee(), "Смена отдела", "Ваш отдел изменён."
    ),
    "user.role_assigned": Rule(
        "role_granted", payload_employee(), "Назначена роль", "Вам назначена роль «{role_code}»."
    ),
    "lesson.review_submitted": Rule(
        "lesson_reviewed", admins, "Новый отзыв на урок", "Урок «{lesson_title}» получил оценку {rating}/5"
    ),
    "csv_import.completed": Rule(
        "import_finished",
        admins,
        "Импорт сотрудников завершён",
        "Создано: {created_rows}, пропущено: {skipped_rows}, ошибок: {error_rows}",
    ),
    "user.invited": Rule(
        "employee_invited", admins, "Сотрудник приглашён", "Приглашение отправлено на {email}"
    ),
    "lesson.published": Rule(
        "lesson_published",
        admins,
        "Урок опубликован",
        "Опубликована новая версия урока «{lesson_title}» (v{version_number})",
    ),
    "course.created": Rule("course_created", admins, "Создан курс", "Создан курс «{course_title}»"),
    "department.moved": Rule(
        "department_moved",
        admins,
        "Структура департаментов обновлена",
        "Департамент перемещён в другое подразделение",
    ),
    "user.deleted": Rule("employee_deleted", admins, "Сотрудник удалён", "Сотрудник удалён из организации"),
    "ai.run_completed": Rule(
        "ai_run_completed",
        actor,
        "ИИ-агент выполнил запрос",
        "Откройте диалог с агентом, чтобы посмотреть результат",
    ),
    "ai.confirmation_required": Rule(
        "ai_confirmation_required",
        actor,
        "ИИ-агент ждёт подтверждения",
        "Требуется подтвердить действие: {action}",
    ),
    "ai.escalation_created": Rule(
        "ai_escalation",
        payload_users("recipient_ids"),
        "Вопрос методологу",
        "Сотрудник просит помощи по уроку «{lesson_title}»",
    ),
    "ai.run_failed": Rule("ai_run_failed", actor, "ИИ-агент не смог выполнить запрос", "{error}"),
    "kb.personal_space.exported": Rule(
        "kb_personal_space_exported",
        payload_employee("owner_id"),
        "Личное пространство выгружено",
        "Администратор выгрузил копию вашего личного пространства. Причина: {reason}",
    ),
    "kb.agent_memory.updated": Rule(
        "kb_agent_memory_updated",
        payload_users("notify_ids"),
        "ИИ обновил правила или навыки",
        "ИИ дополнил «{document_title}» по итогам диалогов. Изменение можно откатить в истории версий.",
    ),
    "kb.proposal.created": Rule(
        "kb_proposal_created",
        payload_users("notify_ids"),
        "Предложены изменения документа",
        "Проверьте изменения документа «{document_title}»",
    ),
}


class _SafeDict(dict[str, Any]):
    def __missing__(self, key: str) -> str:
        return "—"


async def _context(session: AsyncSession, env: dict[str, Any]) -> dict[str, Any]:
    payload = dict(env.get("payload") or {})
    ctx: dict[str, Any] = {
        k: v for k, v in payload.items() if isinstance(v, (str, int, float, bool)) or v is None
    }
    lesson_id = _uuid(payload.get("lesson_id"))
    if lesson_id:
        ctx["lesson_title"] = (
            await session.scalar(select(Lesson.title).where(Lesson.id == lesson_id)) or "урок"
        )
    course_id = _uuid(payload.get("course_id")) or (
        _uuid(env.get("aggregate_id")) if env.get("aggregate_type") == "course" else None
    )
    if course_id:
        ctx["course_title"] = (
            await session.scalar(select(Course.title).where(Course.id == course_id)) or "курс"
        )
    if ctx.get("score_percent") is None and "score_percent" in payload:
        ctx["score_percent"] = "—"
    return ctx


async def handle_event(session: AsyncSession, env: dict[str, Any]) -> int:
    """Apply rules for one envelope; returns number of notifications created. Runs in caller's transaction."""
    event_type = env.get("event_type")
    org_id = _uuid(env.get("organization_id"))
    event_id = _uuid(env.get("event_id"))
    if event_type == "attempt.completed" and org_id:
        employee_id = _uuid((env.get("payload") or {}).get("employee_id")) or _uuid(env.get("actor_id"))
        if employee_id:
            await award_achievements(session, org_id, employee_id)
    rule = RULES.get(str(event_type))
    if rule is None or org_id is None or event_id is None:
        return 0
    recipients = await rule.recipients(session, env)
    if not recipients:
        return 0
    ctx = await _context(session, env)
    values = _SafeDict(ctx)
    title = rule.title.format_map(values)
    body = rule.body.format_map(values)
    data = {k: v for k, v in ctx.items() if f"{{{k}}}" in rule.body or k.endswith("_id")}
    created = 0
    for user_id in dict.fromkeys(recipients):
        result = await session.execute(
            insert(Notification)
            .values(
                id=uuid.uuid4(),
                organization_id=org_id,
                user_id=user_id,
                type=rule.type,
                title=title,
                body=body,
                data=data,
                event_id=event_id,
            )
            .on_conflict_do_nothing(index_elements=["event_id", "user_id"])
            .returning(Notification.id)
        )
        created += result.scalar() is not None
    return created
