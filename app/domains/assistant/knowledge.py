"""Access-checked lesson materials for the chat assistant.

Every read goes through the server-side rules, never through anything the client or the model says:
- employee: only published lessons assigned to them, in the version pinned by the assignment,
  with answer keys removed;
- content manager (admin, methodist, lessons:manage): lessons of their company including drafts.
A lesson the user may not see is indistinguishable from a missing one (404).
"""

import html
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.permissions import CurrentUser
from app.db.base import QUESTION_TYPES, AssignmentStatus, BlockType, LessonStatus
from app.db.models import Assignment, Block, Lesson, LessonVersion
from app.domains.lessons import service as lessons

ACCESS_GRANTING_STATUSES = (
    AssignmentStatus.assigned,
    AssignmentStatus.in_progress,
    AssignmentStatus.completed,
)
LESSON_NOT_FOUND = "Lesson not found"


def plain(value: Any) -> str:
    text = re.sub(r"<(br|/p|/li|/h[1-4])\s*/?>", "\n", str(value or ""), flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def render_block(block_type: str, payload: dict[str, Any], *, with_keys: bool) -> str:
    """Text of a block for the model. Answer keys are included only for content managers."""
    if block_type == BlockType.text:
        return plain(payload.get("content"))
    if block_type == BlockType.definition_card:
        return f"Определение. {plain(payload.get('term'))} — {plain(payload.get('definition'))}"
    if block_type == BlockType.image:
        alt = plain(payload.get("alt"))
        return f"[Картинка{': ' + alt if alt else ''}]"
    if block_type == BlockType.video_link:
        return "[Внешнее видео — его содержание ассистенту недоступно]"
    if block_type == BlockType.video_file:
        return "[Видео — его содержание ассистенту недоступно]"
    if block_type in QUESTION_TYPES:
        lines = [f"Вопрос теста. {plain(payload.get('prompt'))}"]
        if block_type == BlockType.question_matching:
            left = ", ".join(plain(i.get("label")) for i in payload.get("left_items") or [])
            right = ", ".join(plain(i.get("label")) for i in payload.get("right_items") or [])
            lines.append(f"Сопоставить: {left} ↔ {right}")
            if with_keys:
                lines.append(f"Правильные пары: {payload.get('correct_pairs')}")
        else:
            options = payload.get("options") or {}
            lines.append("Варианты: " + "; ".join(f"{k}) {plain(v)}" for k, v in options.items()))
            if with_keys:
                correct = payload.get("correct_option_key") or payload.get("correct_option_keys")
                lines.append(f"Правильный ответ: {correct}")
        return "\n".join(lines)
    return ""


@dataclass(slots=True)
class LessonDoc:
    lesson_id: uuid.UUID
    title: str
    description: str | None
    tags: list[str]
    version_id: uuid.UUID
    version_number: int
    is_draft: bool
    with_keys: bool
    blocks: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    @property
    def source(self) -> dict[str, Any]:
        return {"lesson_id": str(self.lesson_id), "title": self.title, "url": f"/lessons/{self.lesson_id}"}

    def text(self, limit: int | None = None) -> str:
        parts = [f"Урок: {self.title}"]
        if self.description:
            parts.append(plain(self.description))
        parts.extend(t for t in (render_block(bt, p, with_keys=self.with_keys) for bt, p in self.blocks) if t)
        text = "\n\n".join(parts)
        return text if limit is None or len(text) <= limit else text[:limit] + "\n[…материал обрезан]"

    @property
    def has_text_content(self) -> bool:
        return any(
            bt not in (BlockType.video_link, BlockType.video_file, BlockType.image) for bt, _ in self.blocks
        )


def is_manager(user: CurrentUser) -> bool:
    return user.is_content_manager or bool(user.grants_with("lessons:manage"))


async def _doc(
    session: AsyncSession, lesson: Lesson, version: LessonVersion, *, with_keys: bool
) -> LessonDoc:
    blocks = list(
        await session.scalars(
            select(Block).where(Block.lesson_version_id == version.id).order_by(Block.position, Block.id)
        )
    )
    return LessonDoc(
        lesson_id=lesson.id,
        title=version.title or lesson.title,
        description=version.description,
        tags=list(lesson.tags or []),
        version_id=version.id,
        version_number=version.version_number,
        is_draft=version.status == LessonStatus.draft,
        with_keys=with_keys,
        blocks=[(str(b.type.value if hasattr(b.type, "value") else b.type), dict(b.payload)) for b in blocks],
    )


async def _manager_version(session: AsyncSession, lesson: Lesson) -> LessonVersion | None:
    """What the author sees in the editor: the draft if there is one, otherwise the current version."""
    draft = await lessons.current_draft(session, lesson.id)
    if draft is not None:
        return draft
    if lesson.current_version_id:
        return await session.get(LessonVersion, lesson.current_version_id)
    return await lessons.latest_version(session, lesson.id)


async def _employee_version(session: AsyncSession, user: CurrentUser, lesson: Lesson) -> LessonVersion | None:
    if lesson.status != LessonStatus.published:
        return None
    version_id = await session.scalar(
        select(Assignment.lesson_version_id)
        .where(
            Assignment.organization_id == user.organization_id,
            Assignment.employee_id == user.id,
            Assignment.lesson_id == lesson.id,
            Assignment.status.in_(ACCESS_GRANTING_STATUSES),
        )
        .order_by(Assignment.created_at.desc(), Assignment.id)
        .limit(1)
    )
    if version_id is None:
        return None
    version = await session.get(LessonVersion, version_id)
    if version is None or version.status == LessonStatus.draft:
        return None
    return version


async def load_lesson(session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID) -> LessonDoc:
    lesson = await session.get(Lesson, lesson_id)
    if lesson is None:
        raise NotFoundError(LESSON_NOT_FOUND)
    if user.is_content_manager or lessons.can_manage_lessons(user, lesson):
        if not await lessons.can_view(session, user, lesson):
            raise NotFoundError(LESSON_NOT_FOUND)
        version = await _manager_version(session, lesson)
        with_keys = True
    else:
        version = await _employee_version(session, user, lesson)
        with_keys = False
    if version is None:
        raise NotFoundError(LESSON_NOT_FOUND)
    return await _doc(session, lesson, version, with_keys=with_keys)


async def load_manageable_lesson(session: AsyncSession, user: CurrentUser, lesson_id: uuid.UUID) -> LessonDoc:
    """Editor scenarios: the lesson must be editable by the user (404/403 exactly like the lessons API)."""
    lesson = await lessons.get_manageable_lesson(session, user, lesson_id)
    version = await _manager_version(session, lesson)
    if version is None:
        raise NotFoundError(LESSON_NOT_FOUND)
    return await _doc(session, lesson, version, with_keys=True)


async def allowed_lessons(
    session: AsyncSession, user: CurrentUser, *, exclude: set[uuid.UUID] | None = None, limit: int = 200
) -> list[LessonDoc]:
    """Every lesson the user may ask about (besides the one already loaded as the current lesson)."""
    exclude = exclude or set()
    docs: list[LessonDoc] = []
    if is_manager(user):
        rows = await session.scalars(
            select(Lesson)
            .where(Lesson.organization_id == user.organization_id)
            .order_by(Lesson.updated_at.desc(), Lesson.id)
            .limit(limit)
        )
        for lesson in rows:
            if lesson.id in exclude:
                continue
            version = await _manager_version(session, lesson)
            if version is not None:
                docs.append(await _doc(session, lesson, version, with_keys=True))
        return docs
    lesson_ids = list(
        await session.scalars(
            select(Assignment.lesson_id)
            .where(
                Assignment.organization_id == user.organization_id,
                Assignment.employee_id == user.id,
                Assignment.status.in_(ACCESS_GRANTING_STATUSES),
            )
            .distinct()
            .limit(limit)
        )
    )
    for lesson_id in lesson_ids:
        if lesson_id in exclude:
            continue
        lesson = await session.get(Lesson, lesson_id)
        version = await _employee_version(session, user, lesson) if lesson is not None else None
        if lesson is not None and version is not None:
            docs.append(await _doc(session, lesson, version, with_keys=False))
    return docs


_WORD = re.compile(r"[a-zа-яё0-9]{3,}", re.IGNORECASE)


def _stems(text: str) -> set[str]:
    return {w[:5] for w in _WORD.findall(text.lower())}


def rank_by_question(question: str, docs: list[LessonDoc]) -> list[tuple[LessonDoc, int]]:
    """Cheap lexical relevance (word-stem overlap). Task 2 replaces this with the chunk index."""
    wanted = _stems(question)
    scored = [(doc, len(wanted & _stems(doc.text()))) for doc in docs]
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored


async def access_scope(session: AsyncSession, user: CurrentUser) -> dict[uuid.UUID, uuid.UUID]:
    """lesson_id -> version_id for every lesson the user may read right now (same rules as `load_lesson`).

    The single source of truth for search filters and for re-checking sources in old history.
    The company always comes from the authenticated user, never from request data.
    """
    if is_manager(user):
        rows = (
            await session.execute(
                select(
                    Lesson.id,
                    Lesson.current_version_id,
                    LessonVersion.id,
                    LessonVersion.status,
                    LessonVersion.version_number,
                )
                .join(LessonVersion, LessonVersion.lesson_id == Lesson.id)
                .where(Lesson.organization_id == user.organization_id)
                .order_by(Lesson.id, LessonVersion.version_number.desc())
            )
        ).all()
        scope: dict[uuid.UUID, uuid.UUID] = {}
        drafts: set[uuid.UUID] = set()
        for lesson_id, current_id, version_id, status, _ in rows:
            if status == LessonStatus.draft and lesson_id not in drafts:
                scope[lesson_id] = version_id  # the editor view: the newest draft wins
                drafts.add(lesson_id)
            elif lesson_id not in scope:
                scope[lesson_id] = current_id or version_id
        return scope
    rows = (
        await session.execute(
            select(Assignment.lesson_id, Assignment.lesson_version_id)
            .join(Lesson, Lesson.id == Assignment.lesson_id)
            .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
            .where(
                Assignment.organization_id == user.organization_id,
                Assignment.employee_id == user.id,
                Assignment.status.in_(ACCESS_GRANTING_STATUSES),
                Lesson.status == LessonStatus.published,
                LessonVersion.status != LessonStatus.draft,
            )
            .order_by(Assignment.lesson_id, Assignment.created_at.desc(), Assignment.id)
        )
    ).all()
    scope = {}
    for lesson_id, version_id in rows:
        scope.setdefault(lesson_id, version_id)  # the latest access-granting assignment
    return scope


async def answer_key_blocks(
    session: AsyncSession, version_ids: list[uuid.UUID]
) -> list[tuple[str, dict[str, Any]]]:
    """Question blocks (with keys) of the given versions — for the server-side check of replies only."""
    if not version_ids:
        return []
    rows = await session.scalars(
        select(Block).where(Block.lesson_version_id.in_(version_ids), Block.type.in_(list(QUESTION_TYPES)))
    )
    return [(str(b.type.value if hasattr(b.type, "value") else b.type), dict(b.payload)) for b in rows]
