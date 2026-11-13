"""Employee-side data for assistant scenarios, scoped to the user's own assignments.

Everything an employee scenario may show the model comes from here, so the
scope rule lives in one place: only lessons the employee is assigned
(not revoked, lesson published), read from the version pinned by the
assignment. Question blocks are never exposed — their correct answers must not
leak through the assistant.
"""

from __future__ import annotations

import html
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assignments.models import Assignment, Attempt
from app.lessons.models import Block, Lesson, LessonVersion

OPEN_STATUSES = ("assigned", "in_progress")
_TRUNCATED = "\n[…lesson text truncated]"


@dataclass(frozen=True)
class AssignedLesson:
    assignment_id: uuid.UUID
    lesson_id: uuid.UUID
    version_id: uuid.UUID
    title: str
    status: str  # assignment status
    due_at: datetime | None
    is_required: bool
    created_at: datetime
    progress_percent: int = 0

    def is_overdue(self, now: datetime) -> bool:
        return self.status in OPEN_STATUSES and self.due_at is not None and self.due_at < now

    def as_dict(self, now: datetime) -> dict[str, Any]:
        return {
            "assignment_id": str(self.assignment_id),
            "lesson_id": str(self.lesson_id),
            "title": self.title,
            "status": self.status,
            "due_at": self.due_at.isoformat() if self.due_at else None,
            "is_required": self.is_required,
            "overdue": self.is_overdue(now),
            "progress_percent": self.progress_percent,
        }


async def list_assigned_lessons(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    lesson_id: uuid.UUID | None = None,
    open_only: bool = False,
) -> list[AssignedLesson]:
    """The employee's assigned lessons: one row per lesson (latest assignment)."""
    stmt = (
        select(Assignment, LessonVersion.title)
        .join(Lesson, Lesson.id == Assignment.lesson_id)
        .join(LessonVersion, LessonVersion.id == Assignment.lesson_version_id)
        .where(
            Assignment.organization_id == organization_id,
            Assignment.employee_id == employee_id,
            Assignment.status != "revoked",
            Lesson.organization_id == organization_id,
            Lesson.status == "published",
        )
        .order_by(Assignment.created_at.desc(), Assignment.id)
    )
    if lesson_id is not None:
        stmt = stmt.where(Assignment.lesson_id == lesson_id)
    if open_only:
        stmt = stmt.where(Assignment.status.in_(OPEN_STATUSES))
    rows = (await session.execute(stmt)).all()

    latest: dict[uuid.UUID, tuple[Assignment, str]] = {}
    for assignment, title in rows:
        latest.setdefault(assignment.lesson_id, (assignment, title))

    progress: dict[uuid.UUID, int] = {}
    if latest:
        attempts = await session.execute(
            select(Attempt)
            .where(
                Attempt.assignment_id.in_([a.id for a, _ in latest.values()]),
                Attempt.status != "abandoned",
            )
            .order_by(Attempt.started_at.desc())
        )
        for attempt in attempts.scalars():
            progress.setdefault(attempt.assignment_id, attempt.progress_percent)

    items = [
        AssignedLesson(
            assignment_id=a.id,
            lesson_id=a.lesson_id,
            version_id=a.lesson_version_id,
            title=title,
            status=a.status,
            due_at=a.due_at,
            is_required=a.is_required,
            created_at=a.created_at,
            progress_percent=progress.get(a.id, 0),
        )
        for a, title in latest.values()
    ]
    items.sort(key=lambda i: (i.due_at is None, i.due_at or datetime.max.replace(tzinfo=timezone.utc), i.title))
    return items


async def get_assigned_lesson(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID,
    lesson_id: uuid.UUID,
) -> AssignedLesson | None:
    items = await list_assigned_lessons(
        session, organization_id=organization_id, employee_id=employee_id, lesson_id=lesson_id
    )
    return items[0] if items else None


def rank_recommendations(
    candidates: list[AssignedLesson], *, now: datetime, limit: int
) -> list[AssignedLesson]:
    """Order unfinished assignments by urgency and keep the first ``limit``.

    Deadline first (overdue ones are the earliest dates, so they lead), then
    lessons without a deadline; ties: required before optional, started before
    not started, older assignment first.
    """
    far_future = datetime.max.replace(tzinfo=timezone.utc)
    open_items = [c for c in candidates if c.status in OPEN_STATUSES]
    open_items.sort(
        key=lambda c: (
            c.due_at is None,
            c.due_at or far_future,
            not c.is_required,
            c.status != "in_progress",
            c.created_at,
        )
    )
    return open_items[:limit]


_BREAKS = re.compile(r"</(?:p|h[1-6]|blockquote|pre|ul|ol)>|<br\s*/?>", re.IGNORECASE)
_LI_OPEN = re.compile(r"<li[^>]*>", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")


def html_to_text(content: str) -> str:
    text = _LI_OPEN.sub("\n- ", content)
    text = _BREAKS.sub("\n", text)
    text = html.unescape(_TAGS.sub("", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


async def lesson_version_text(
    session: AsyncSession, *, version_id: uuid.UUID, max_chars: int
) -> str:
    """Readable text of a lesson version: text, definitions and video links only."""
    result = await session.execute(
        select(Block).where(Block.lesson_version_id == version_id).order_by(Block.position)
    )
    parts: list[str] = []
    for block in result.scalars():
        payload = block.payload
        if block.type == "text":
            parts.append(html_to_text(str(payload.get("content", ""))))
        elif block.type == "definition_card":
            term = html_to_text(str(payload.get("term", "")))
            definition = html_to_text(str(payload.get("definition", "")))
            parts.append(f"{term} — {definition}")
        elif block.type == "video_link":
            parts.append(f"[Video: {payload.get('url', '')}]")
    text = "\n\n".join(p for p in parts if p)
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + _TRUNCATED
    return text
