"""Who may do what in the knowledge base.

Levels: view < edit < approve < manage. Rules (`kb_access_rules`) only add rights: the effective level of a
document is the maximum over the rules of its space and of its ancestors (a document rule covers the
subtree), matched by everyone / user / role / department (a department rule covers its sub-departments).
A responsible person (`kb_responsibles`) has at least `approve` in their scope. Admins have `manage`
everywhere. A document the user may not view is indistinguishable from a missing one (404).
"""

import uuid
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Literal

from sqlalchemy import ColumnElement, and_, false, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, NotFoundError
from app.core.permissions import CurrentUser, check_permission
from app.db.base import KBAccessLevel, KBSubjectType
from app.db.models import Department, KBAccessRule, KBDocument, KBResponsible, KBSpace

SPACE_CREATE_PERMISSION = "kb:spaces:create"

type LevelCode = Literal["view", "edit", "approve", "manage"]


class Level(IntEnum):
    none = 0
    view = 1
    edit = 2
    approve = 3
    manage = 4

    @classmethod
    def of(cls, level: KBAccessLevel | str) -> Level:
        return cls[str(level.value if isinstance(level, KBAccessLevel) else level)]

    @property
    def code(self) -> LevelCode | None:
        return _CODES.get(self)


_CODES: dict[Level, LevelCode] = {
    Level.view: "view",
    Level.edit: "edit",
    Level.approve: "approve",
    Level.manage: "manage",
}


@dataclass(slots=True)
class Principal:
    user: CurrentUser
    space_levels: dict[uuid.UUID, Level] = field(default_factory=dict)
    # (space_id, path of the document the rule is attached to, level)
    document_grants: list[tuple[uuid.UUID, str, Level]] = field(default_factory=list)

    @property
    def is_admin(self) -> bool:
        return self.user.is_admin

    def level(self, space_id: uuid.UUID, path: str | None = None) -> Level:
        if self.is_admin:
            return Level.manage
        best = self.space_levels.get(space_id, Level.none)
        if path is not None:
            for grant_space, grant_path, grant_level in self.document_grants:
                if grant_space == space_id and path.startswith(grant_path) and grant_level > best:
                    best = grant_level
        return best

    def document_level(self, document: KBDocument) -> Level:
        return self.level(document.space_id, document.path)

    def space_ids(self) -> set[uuid.UUID]:
        """Spaces where the user sees at least one document."""
        visible = {s for s, lvl in self.space_levels.items() if lvl >= Level.view}
        return visible | {s for s, _, lvl in self.document_grants if lvl >= Level.view}

    def viewable(
        self, space_column: ColumnElement[uuid.UUID], path_column: ColumnElement[str]
    ) -> ColumnElement[bool]:
        """SQL condition: the row's document is viewable (applied inside queries, never after them)."""
        if self.is_admin:
            return true()
        full = [s for s, lvl in self.space_levels.items() if lvl >= Level.view]
        conditions: list[ColumnElement[bool]] = []
        if full:
            conditions.append(space_column.in_(full))
        for space_id, path, lvl in self.document_grants:
            if lvl >= Level.view and space_id not in full:
                conditions.append(and_(space_column == space_id, path_column.startswith(path)))
        return or_(*conditions) if conditions else false()

    @property
    def can_create_spaces(self) -> bool:
        return check_permission(self.user, SPACE_CREATE_PERMISSION) or bool(
            self.user.grants_with(SPACE_CREATE_PERMISSION)
        )


async def _department_ancestors(session: AsyncSession, user: CurrentUser) -> list[uuid.UUID]:
    if user.department_id is None:
        return []
    path = await session.scalar(select(Department.path).where(Department.id == user.department_id))
    return [uuid.UUID(p) for p in (path or "").strip("/").split("/") if p]


async def principal(session: AsyncSession, user: CurrentUser) -> Principal:
    """Rights of the user in the knowledge base, loaded once per session (request)."""
    cache: dict[uuid.UUID, Principal] = session.info.setdefault("kb_principal", {})
    cached = cache.get(user.id)
    if cached is not None:
        return cached
    result = Principal(user=user)
    if not user.is_admin:
        departments = await _department_ancestors(session, user)
        matches = [
            KBAccessRule.subject_type == KBSubjectType.all,
            and_(KBAccessRule.subject_type == KBSubjectType.user, KBAccessRule.subject_id == user.id),
            and_(
                KBAccessRule.subject_type == KBSubjectType.role,
                KBAccessRule.subject_role.in_(sorted(user.effective_roles)),
            ),
        ]
        if departments:
            matches.append(
                and_(
                    KBAccessRule.subject_type == KBSubjectType.department,
                    KBAccessRule.subject_id.in_(departments),
                )
            )
        rules = await session.execute(
            select(KBAccessRule.space_id, KBAccessRule.level, KBDocument.path)
            .join(KBSpace, KBSpace.id == KBAccessRule.space_id)
            .outerjoin(KBDocument, KBDocument.id == KBAccessRule.document_id)
            .where(
                KBAccessRule.organization_id == user.organization_id,
                KBSpace.archived_at.is_(None),
                or_(*matches),
            )
        )
        responsible = await session.execute(
            select(KBResponsible.space_id, KBDocument.path)
            .join(KBSpace, KBSpace.id == KBResponsible.space_id)
            .outerjoin(KBDocument, KBDocument.id == KBResponsible.document_id)
            .where(
                KBResponsible.organization_id == user.organization_id,
                KBResponsible.user_id == user.id,
                KBSpace.archived_at.is_(None),
            )
        )
        grants: list[tuple[uuid.UUID, str | None, Level]] = [
            (space_id, path, Level.of(level)) for space_id, level, path in rules.all()
        ]
        grants.extend((space_id, path, Level.approve) for space_id, path in responsible.all())
        for space_id, path, lvl in grants:
            if path is None:
                if lvl > result.space_levels.get(space_id, Level.none):
                    result.space_levels[space_id] = lvl
            else:
                result.document_grants.append((space_id, path, lvl))
    cache[user.id] = result
    return result


def forget(session: AsyncSession) -> None:
    """Drop cached rights after rules or responsibles change within the session."""
    session.info.pop("kb_principal", None)


async def get_space(
    session: AsyncSession, user: CurrentUser, space_id: uuid.UUID, required: Level = Level.view
) -> tuple[KBSpace, Level]:
    space = await session.scalar(
        select(KBSpace).where(
            KBSpace.id == space_id,
            KBSpace.organization_id == user.organization_id,
            KBSpace.archived_at.is_(None),
        )
    )
    if space is None:
        raise NotFoundError("Knowledge base not found")
    who = await principal(session, user)
    level = who.level(space.id)
    if level < Level.view and space.id not in who.space_ids():
        raise NotFoundError("Knowledge base not found")
    if required > Level.view and level < required:
        raise ForbiddenError("Insufficient rights in this knowledge base")
    return space, level


async def get_document(
    session: AsyncSession,
    user: CurrentUser,
    document_id: uuid.UUID,
    required: Level = Level.view,
    *,
    lock: bool = False,
) -> tuple[KBDocument, Level]:
    stmt = (
        select(KBDocument)
        .join(KBSpace, KBSpace.id == KBDocument.space_id)
        .where(
            KBDocument.id == document_id,
            KBDocument.organization_id == user.organization_id,
            KBDocument.archived_at.is_(None),
            KBSpace.archived_at.is_(None),
        )
    )
    if lock:
        stmt = stmt.with_for_update(of=KBDocument)
    document = await session.scalar(stmt)
    if document is None:
        raise NotFoundError("Document not found")
    level = (await principal(session, user)).document_level(document)
    if level < Level.view:
        raise NotFoundError("Document not found")
    if level < required:
        raise ForbiddenError("Insufficient rights for this document")
    return document, level
