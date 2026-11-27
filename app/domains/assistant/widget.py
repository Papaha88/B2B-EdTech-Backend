"""What the chat widget may show to the current user on the current page.

The client hides buttons by this description, but nothing here grants access: every request is validated
again by the scenario itself (role, lesson access, plan), so a hand-made request gets 403/404 anyway.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.errors import AppError
from app.core.permissions import CurrentUser
from app.domains.assistant import knowledge

PAGE_TYPES = ("lesson_player", "dashboard", "lesson_editor", "admin_dashboard")


@dataclass(frozen=True, slots=True)
class QuickAction:
    id: str
    label: str
    action_type: str
    pages: tuple[str, ...]
    audience: str  # everyone | manager | admin
    requires_lesson: bool = False
    requires_selected_text: bool = False
    needs_input: bool = False  # the user types the request; otherwise `message` is sent as is
    message: str | None = None
    block_type: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "action_type": self.action_type,
            "requires_lesson": self.requires_lesson,
            "requires_selected_text": self.requires_selected_text,
            "needs_input": self.needs_input,
            "message": self.message,
            "block_type": self.block_type,
        }


QUICK_ACTIONS: tuple[QuickAction, ...] = (
    # lesson player
    QuickAction(
        "summary", "📝 Краткий конспект", "summarize", ("lesson_player",), "everyone", requires_lesson=True
    ),
    QuickAction(
        "explain_simply",
        "💡 Объясни проще",
        "qa",
        ("lesson_player",),
        "everyone",
        requires_lesson=True,
        message="Объясни материал этого урока простыми словами.",
    ),
    QuickAction(
        "quiz_me", "🎯 Проверь меня по уроку", "quiz_me", ("lesson_player",), "everyone", requires_lesson=True
    ),
    # personal dashboard
    QuickAction(
        "recommend",
        "🚀 Что поучить дальше?",
        "recommend",
        ("dashboard",),
        "everyone",
        message="Что мне поучить дальше?",
    ),
    QuickAction(
        "search_my_lessons", "🔍 Найти в моих уроках", "qa", ("dashboard",), "everyone", needs_input=True
    ),
    # lesson editor (authors)
    QuickAction(
        "improve_text",
        "✨ Улучшить текст",
        "editor_improve",
        ("lesson_editor",),
        "manager",
        requires_selected_text=True,
        message="Улучши текст: сделай его яснее и грамотнее, сохрани смысл.",
    ),
    QuickAction(
        "shorten_text",
        "✂️ Сократить текст",
        "editor_improve",
        ("lesson_editor",),
        "manager",
        requires_selected_text=True,
        message="Сократи текст, сохранив главное.",
    ),
    QuickAction(
        "generate_text_block",
        "📄 Сгенерировать блок",
        "editor_generate_block",
        ("lesson_editor",),
        "manager",
        needs_input=True,
        block_type="text",
    ),
    QuickAction(
        "generate_question",
        "❓ Вопрос с четырьмя ответами",
        "editor_generate_block",
        ("lesson_editor",),
        "manager",
        needs_input=True,
        block_type="question_single",
    ),
    QuickAction(
        "generate_definition",
        "📇 Карточка-определение",
        "editor_generate_block",
        ("lesson_editor",),
        "manager",
        needs_input=True,
        block_type="definition_card",
    ),
    # admin dashboard
    QuickAction(
        "lagging_summary",
        "📊 Сводка по отстающим",
        "analytics",
        ("admin_dashboard",),
        "admin",
        message="Кто из сотрудников отстаёт по назначенным урокам?",
    ),
    QuickAction(
        "lessons_summary",
        "📈 Итоги по урокам",
        "analytics",
        ("admin_dashboard",),
        "admin",
        message="Какие итоги по урокам: сколько назначено, завершено и какой средний процент правильных ответов?",
    ),
)


def _allowed(action: QuickAction, user: CurrentUser) -> bool:
    if action.audience == "admin":
        return user.is_admin
    if action.audience == "manager":
        return knowledge.is_manager(user)
    return True


async def capabilities(
    session: AsyncSession,
    user: CurrentUser,
    settings: Settings,
    page_type: str | None,
    lesson_id: uuid.UUID | None,
) -> dict[str, Any]:
    manager = knowledge.is_manager(user)
    lesson: dict[str, Any] | None = None
    lesson_accessible = False
    if lesson_id is not None:
        try:
            loader = (
                knowledge.load_manageable_lesson if page_type == "lesson_editor" else knowledge.load_lesson
            )
            doc = await loader(session, user, lesson_id)
            lesson = {"lesson_id": doc.lesson_id, "title": doc.title, "is_draft": doc.is_draft}
            lesson_accessible = True
        except AppError:
            lesson = None  # not visible to this user: the widget falls back to the knowledge-base context
    actions = [
        a.as_dict()
        for a in QUICK_ACTIONS
        if (page_type is None or page_type in a.pages)
        and _allowed(a, user)
        and (not a.requires_lesson or lesson_accessible)
    ]
    if lesson is not None:
        badge = {"kind": "lesson", "label": f"Урок: {lesson['title']}", **lesson}
    else:
        # never "the whole knowledge base" for an employee: they only search what is assigned to them
        label = "Уроки компании, включая черновики" if manager else "Мои назначенные уроки"
        badge = {
            "kind": "knowledge_base",
            "label": label,
            "lesson_id": None,
            "title": None,
            "is_draft": False,
        }
    return {
        "role": "admin" if user.is_admin else "manager" if manager else "employee",
        "page_type": page_type,
        "context": badge,
        "lesson_accessible": lesson_accessible if lesson_id is not None else None,
        "quick_actions": actions,
        "limits": {
            "message_max_chars": settings.ai_assistant_message_max_chars,
            "selected_text_max_chars": settings.ai_assistant_selected_text_max_chars,
        },
        "streaming": False,
        "reply_format": "plain_text",  # render replies as text; never as HTML
        "can_escalate": True,
        "can_rate": True,
    }
