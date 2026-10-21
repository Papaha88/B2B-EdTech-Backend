"""Event-to-notification mapping rules.

Each rule defines how a domain event becomes one or more in-app notifications:
- ``recipient_strategy``: who gets the notification
- ``title`` / ``body_template``: text with {placeholder} fields
- ``enrich``: DB lookups needed to fill placeholders

Strategies:
- ``event_employee``: the employee_id from the event payload
- ``event_actor``: the actor_id from the event envelope (confirmation)
- ``org_admins``: all users with role_code='admin' in the org
- ``org_methodists``: all users with role_code='methodist' in the org
- ``event_actor_if_admin``: actor only if they are an admin (e.g., AI session)
"""

from __future__ import annotations

from typing import Any

# fmt: off
NOTIFICATION_RULES: dict[str, dict[str, Any]] = {
    # --- Employee notifications ---
    "assignment.created": {
        "type": "lesson_assigned",
        "recipient_strategy": "event_employee",
        "title": "Назначен новый урок",
        "body_template": "Вам назначен урок «{lesson_title}»",
        "enrich": ["lesson_title"],
        "payload_fields": ["employee_id", "lesson_id"],
    },
    "assignment.revoked": {
        "type": "lesson_unassigned",
        "recipient_strategy": "event_employee",
        "title": "Назначение отменено",
        "body_template": "Урок «{lesson_title}» больше не назначен вам",
        "enrich": ["lesson_title"],
        "payload_fields": ["employee_id", "lesson_id"],
    },
    "attempt.completed": {
        "type": "lesson_completed",
        "recipient_strategy": "event_actor",
        "title": "Урок пройден",
        "body_template": "«{lesson_title}» — оценка: {score_percent}%",
        "enrich": ["lesson_title"],
        "payload_fields": ["score_percent"],
    },
    "achievement.earned": {
        "type": "achievement_earned",
        "recipient_strategy": "event_employee",
        "title": "Новое достижение!",
        "body_template": "Получено достижение «{level_title}»",
        "enrich": [],
        "payload_fields": [
            "employee_id",
            "achievement_id",
            "achievement_title",
            "level",
            "level_title",
        ],
    },
    "user.activated": {
        "type": "account_activated",
        "recipient_strategy": "event_actor",
        "title": "Аккаунт активирован",
        "body_template": "Ваш аккаунт активирован. Добро пожаловать!",
        "enrich": [],
        "payload_fields": [],
    },
    "user.department_changed": {
        "type": "department_changed",
        "recipient_strategy": "event_employee",
        "title": "Смена отдела",
        "body_template": "Вы переведены в другой отдел",
        "enrich": [],
        "payload_fields": ["employee_id"],
    },
    "user.role_assigned": {
        "type": "role_granted",
        "recipient_strategy": "event_employee",
        "title": "Назначена роль",
        "body_template": "Вам назначена новая роль",
        "enrich": [],
        "payload_fields": ["employee_id"],
    },

    # --- Admin notifications ---
    "lesson.review_submitted": {
        "type": "lesson_reviewed",
        "recipient_strategy": "org_admins",
        "title": "Новый отзыв на урок",
        "body_template": "Урок получил новую оценку {rating}/5",
        "enrich": ["lesson_title"],
        "payload_fields": ["lesson_id", "rating"],
    },
    "csv_import.completed": {
        "type": "import_finished",
        "recipient_strategy": "org_admins",
        "title": "Импорт сотрудников завершён",
        "body_template": "Создано: {created_rows}, пропущено: {skipped_rows}, ошибок: {error_rows}",
        "enrich": [],
        "payload_fields": ["created_rows", "skipped_rows", "error_rows"],
    },
    "user.invited": {
        "type": "employee_invited",
        "recipient_strategy": "org_admins",
        "title": "Сотрудник приглашён",
        "body_template": "Приглашение отправлено",
        "enrich": [],
        "payload_fields": [],
    },
    "ai.session.completed": {
        "type": "ai_session_done",
        "recipient_strategy": "org_admins",
        "title": "AI-сессия завершена",
        "body_template": "Выполнено {actions_count} действий за {turns} шагов",
        "enrich": [],
        "payload_fields": ["actions_count", "turns"],
    },
    "lesson.published": {
        "type": "lesson_published",
        "recipient_strategy": "org_admins",
        "title": "Урок опубликован",
        "body_template": "Опубликована новая версия урока (v{version_number})",
        "enrich": ["lesson_title"],
        "payload_fields": ["version_number"],
    },
    "course.created": {
        "type": "course_created",
        "recipient_strategy": "org_admins",
        "title": "Создан курс",
        "body_template": "В организации создан новый курс",
        "enrich": ["course_title"],
        "payload_fields": [],
    },
    "department.moved": {
        "type": "department_moved",
        "recipient_strategy": "org_admins",
        "title": "Отдел перемещён",
        "body_template": "Структура департаментов обновлена",
        "enrich": [],
        "payload_fields": [],
    },
    "user.deleted": {
        "type": "employee_deleted",
        "recipient_strategy": "org_admins",
        "title": "Сотрудник удалён",
        "body_template": "Сотрудник удалён из организации",
        "enrich": [],
        "payload_fields": [],
    },
}
# fmt: on
