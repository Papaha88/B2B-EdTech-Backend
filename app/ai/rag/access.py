"""Who may read which lesson content through the assistant — decided on the server.

``resolve_scope`` is the single source of that decision. It takes the tenant and
the user from the authenticated session (never from request text or client
parameters), reads the user's role from the database and returns, per lesson,
the one version the user is served:

- employee (any non-admin): the version pinned by each of their live
  assignments, only for lessons published in their own company;
- admin: every lesson of their own company — the draft if one exists, else the
  published version.

Everything that reaches a prompt (retrieval hits, the open lesson, replayed
history) is checked against this scope. Lessons owned by another company are
never in scope, even when shared through a workspace (fail closed).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assignments.models import Assignment
from app.lessons.models import Lesson, LessonVersion
from app.users.models import User


@dataclass
class Scope:
    organization_id: uuid.UUID
    user_id: uuid.UUID
    is_admin: bool
    # lesson_id -> version_id served to this user
    versions: dict[uuid.UUID, uuid.UUID] = field(default_factory=dict)
    version_status: dict[uuid.UUID, str] = field(default_factory=dict)  # version_id -> status
    version_number: dict[uuid.UUID, int] = field(default_factory=dict)  # version_id -> number
    titles: dict[uuid.UUID, str] = field(default_factory=dict)  # lesson_id -> title

    def lesson_ids(self) -> list[uuid.UUID]:
        return list(self.versions)

    def version_ids(self) -> list[uuid.UUID]:
        return list(self.versions.values())

    def allows(self, lesson_id: uuid.UUID, version_id: uuid.UUID | None = None) -> bool:
        served = self.versions.get(lesson_id)
        return served is not None and (version_id is None or served == version_id)


async def resolve_scope(
    session: AsyncSession, *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> Scope:
    """Scope of ``user_id`` inside ``organization_id``; empty if the user is not active there."""
    user = await session.get(User, user_id)
    scope = Scope(organization_id=organization_id, user_id=user_id, is_admin=False)
    if user is None or user.organization_id != organization_id or user.status != "active":
        return scope
    scope.is_admin = user.role_code == "admin"

    if scope.is_admin:
        rows = (
            await session.execute(
                select(LessonVersion, Lesson.title)
                .join(Lesson, Lesson.id == LessonVersion.lesson_id)
                .where(
                    Lesson.organization_id == organization_id,
                    LessonVersion.status.in_(("draft", "published")),
                )
                .order_by(LessonVersion.version_number)
            )
        ).all()
        for version, _title in rows:  # ascending: a draft (newer) replaces the published one
            scope.versions[version.lesson_id] = version.id
    else:
        rows = (
            await session.execute(
                select(LessonVersion, Assignment)
                .join(Assignment, Assignment.lesson_version_id == LessonVersion.id)
                .join(Lesson, Lesson.id == Assignment.lesson_id)
                .where(
                    Assignment.organization_id == organization_id,
                    Assignment.employee_id == user_id,
                    Assignment.status != "revoked",
                    Lesson.organization_id == organization_id,
                    Lesson.status == "published",
                    LessonVersion.status.in_(("published", "archived")),
                )
                .order_by(Assignment.created_at)
            )
        ).all()
        for version, _assignment in rows:  # newest assignment wins
            scope.versions[version.lesson_id] = version.id

    if scope.versions:
        found = (
            await session.execute(
                select(LessonVersion).where(LessonVersion.id.in_(scope.version_ids()))
            )
        ).scalars()
        for version in found:
            scope.version_status[version.id] = version.status
            scope.version_number[version.id] = version.version_number
            scope.titles[version.lesson_id] = version.title
    return scope
