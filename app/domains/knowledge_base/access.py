"""Who may do what in the knowledge base.

Levels: view < edit < approve < manage. Rules (`kb_access_rules`) only add rights: the effective level of a
document is the maximum over the rules of its space and of its ancestors (a document rule covers the
subtree), matched by everyone / user / role / department (a department rule covers its sub-departments).
A responsible person (`kb_responsibles`) has at least `approve` in their scope. A member of a department (and of its
sub-departments) views the department's space; a project manager has the rights of a project responsible. Admins have `manage`
everywhere except personal spaces. A document the user may not view is indistinguishable from a missing one (404).

A personal space has exactly one source of rights: its owner (`manage`). Admin rights, rules, responsible people,
project membership and custom roles never reach another user's personal space. The organization space holds
organization-wide agent rules and skills: every member views it, admins manage it.
"""

import uuid
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Literal

from sqlalchemy import ColumnElement, and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, NotFoundError
from app.core.permissions import CurrentUser, check_permission
from app.db.base import KBAccessLevel, KBSpaceKind, KBSubjectType
from app.db.models import (
    Department,
    KBAccessRule,
    KBDocument,
    KBResponsible,
    KBSpace,
    Project,
    ProjectMember,
    User,
)
from app.domains.access.service import custom_grants
from app.domains.departments.memberships import department_ids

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


def _can_read(permissions: set[str] | frozenset[str]) -> bool:
    return bool({"kb.read", "kb.write"} & permissions)


@dataclass(slots=True)
class Principal:
    user: CurrentUser
    space_levels: dict[uuid.UUID, Level] = field(default_factory=dict)
    # (space_id, path of the document the rule is attached to, level)
    document_grants: list[tuple[uuid.UUID, str, Level]] = field(default_factory=list)
    custom_space: dict[uuid.UUID, set[str]] = field(default_factory=dict)
    custom_documents: list[tuple[uuid.UUID, str, frozenset[str]]] = field(default_factory=list)
    project_managed_spaces: set[uuid.UUID] = field(default_factory=set)
    personal_space_id: uuid.UUID | None = None
    organization_space_id: uuid.UUID | None = None
    foreign_personal: frozenset[uuid.UUID] = frozenset()

    def permits(self, space_id: uuid.UUID, required: Level, path: str | None = None) -> bool:
        if space_id in self.foreign_personal:
            return False
        if self.level(space_id, path) >= required:
            return True
        action = {
            Level.view: "kb.read",
            Level.edit: "kb.write",
            Level.approve: "kb.approve",
            Level.manage: "kb.manage",
        }[required]
        if required == Level.view and _can_read(self.custom_space.get(space_id, set())):
            return True
        if action in self.custom_space.get(space_id, set()):
            return True
        return path is not None and any(
            space == space_id
            and path.startswith(prefix)
            and (_can_read(permissions) if required == Level.view else action in permissions)
            for space, prefix, permissions in self.custom_documents
        )

    def capabilities(self, space_id: uuid.UUID, path: str | None = None) -> list[str]:
        return [
            action
            for required, action in (
                (Level.view, "read"),
                (Level.edit, "write"),
                (Level.approve, "approve"),
                (Level.manage, "manage"),
            )
            if self.permits(space_id, required, path)
        ]

    @property
    def is_admin(self) -> bool:
        return self.user.is_admin

    def level(self, space_id: uuid.UUID, path: str | None = None) -> Level:
        if space_id in self.foreign_personal:
            return Level.none
        if self.is_admin or space_id == self.personal_space_id:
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
        own = {s for s in (self.personal_space_id, self.organization_space_id) if s is not None}
        return (
            visible
            | own
            | {s for s, _, lvl in self.document_grants if lvl >= Level.view}
            | {s for s, permissions in self.custom_space.items() if _can_read(permissions)}
            | {s for s, _, permissions in self.custom_documents if _can_read(permissions)}
        ) - self.foreign_personal

    def viewable(
        self, space_column: ColumnElement[uuid.UUID], path_column: ColumnElement[str]
    ) -> ColumnElement[bool]:
        """SQL condition: the row's document is viewable (applied inside queries, never after them)."""
        hidden = self._foreign_personal_condition(space_column)
        if self.is_admin:
            return hidden
        full = [s for s, lvl in self.space_levels.items() if lvl >= Level.view]
        full.extend(s for s in (self.personal_space_id, self.organization_space_id) if s is not None)
        full.extend(s for s, permissions in self.custom_space.items() if _can_read(permissions))
        conditions: list[ColumnElement[bool]] = []
        if full:
            conditions.append(space_column.in_(full))
        for space_id, path, lvl in self.document_grants:
            if lvl >= Level.view and space_id not in full:
                conditions.append(and_(space_column == space_id, path_column.startswith(path)))
        for space_id, path, permissions in self.custom_documents:
            if _can_read(permissions) and space_id not in full:
                conditions.append(and_(space_column == space_id, path_column.startswith(path)))
        return and_(or_(*conditions), hidden) if conditions else false()

    def _foreign_personal_condition(self, space_column: ColumnElement[uuid.UUID]) -> ColumnElement[bool]:
        return space_column.not_in(
            select(KBSpace.id).where(
                KBSpace.organization_id == self.user.organization_id,
                KBSpace.kind == KBSpaceKind.personal,
                KBSpace.owner_user_id != self.user.id,
            )
        )

    @property
    def can_create_spaces(self) -> bool:
        return check_permission(self.user, SPACE_CREATE_PERMISSION) or bool(
            self.user.grants_with(SPACE_CREATE_PERMISSION)
        )


async def department_ancestors(session: AsyncSession, user: CurrentUser) -> list[uuid.UUID]:
    member = await session.scalar(
        select(User).where(User.id == user.id, User.organization_id == user.organization_id)
    )
    if member is None:
        return []
    memberships = await department_ids(session, member)
    if not memberships:
        return []
    paths = await session.scalars(
        select(Department.path).where(
            Department.id.in_(memberships), Department.organization_id == user.organization_id
        )
    )
    ancestors = {uuid.UUID(part) for path in paths for part in path.strip("/").split("/") if part}
    return sorted(ancestors)


async def principal(session: AsyncSession, user: CurrentUser) -> Principal:
    """Rights of the user in the knowledge base, loaded once per session (request)."""
    cache: dict[uuid.UUID, Principal] = session.info.setdefault("kb_principal", {})
    cached = cache.get(user.id)
    if cached is not None:
        return cached
    result = Principal(user=user)
    special = await session.execute(
        select(KBSpace.id, KBSpace.kind, KBSpace.owner_user_id).where(
            KBSpace.organization_id == user.organization_id,
            KBSpace.kind != KBSpaceKind.shared,
            KBSpace.archived_at.is_(None),
        )
    )
    foreign: set[uuid.UUID] = set()
    for space_id, kind, owner_id in special:
        if kind == KBSpaceKind.organization:
            result.organization_space_id = space_id
        elif owner_id == user.id:
            result.personal_space_id = space_id
        else:
            foreign.add(space_id)
    result.foreign_personal = frozenset(foreign)
    if result.organization_space_id is not None and not user.is_admin:
        result.space_levels[result.organization_space_id] = Level.view
    if not user.is_admin:
        departments = await department_ancestors(session, user)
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
                KBSpace.kind == KBSpaceKind.shared,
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
                KBSpace.kind == KBSpaceKind.shared,
            )
        )
        grants: list[tuple[uuid.UUID, str | None, Level]] = [
            (space_id, path, Level.of(level)) for space_id, level, path in rules.all()
        ]
        grants.extend((space_id, path, Level.approve) for space_id, path in responsible.all())
        if departments:
            department_spaces = await session.scalars(
                select(KBSpace.id).where(
                    KBSpace.organization_id == user.organization_id,
                    KBSpace.department_id.in_(departments),
                    KBSpace.archived_at.is_(None),
                )
            )
            grants.extend((space_id, None, Level.view) for space_id in department_spaces)
        for space_id, path, lvl in grants:
            if path is None:
                if lvl > result.space_levels.get(space_id, Level.none):
                    result.space_levels[space_id] = lvl
            else:
                result.document_grants.append((space_id, path, lvl))
        project_rights = await session.execute(
            select(KBSpace.id, ProjectMember.access_level)
            .join(Project, Project.id == KBSpace.project_id)
            .join(ProjectMember, ProjectMember.project_id == Project.id)
            .where(
                KBSpace.organization_id == user.organization_id,
                KBSpace.archived_at.is_(None),
                Project.archived_at.is_(None),
                ProjectMember.user_id == user.id,
            )
        )
        for space_id, access_level in project_rights:
            result.project_managed_spaces.add(space_id)
            actions = {
                "reader": {"kb.read"},
                "editor": {"kb.read", "kb.write"},
                "responsible": {"kb.read", "kb.write", "kb.approve"},
            }[access_level]
            result.custom_space.setdefault(space_id, set()).update(actions)
        managed = await session.scalars(
            select(KBSpace.id)
            .join(Project, Project.id == KBSpace.project_id)
            .where(
                KBSpace.organization_id == user.organization_id,
                KBSpace.archived_at.is_(None),
                Project.archived_at.is_(None),
                Project.manager_id == user.id,
            )
        )
        for space_id in managed:
            result.project_managed_spaces.add(space_id)
            result.custom_space.setdefault(space_id, set()).update({"kb.read", "kb.write", "kb.approve"})
        custom = await custom_grants(session, user)
        if custom:
            spaces = list(
                await session.scalars(
                    select(KBSpace).where(
                        KBSpace.organization_id == user.organization_id,
                        KBSpace.archived_at.is_(None),
                        KBSpace.kind == KBSpaceKind.shared,
                    )
                )
            )
            departments_by_id = {
                d.id: d
                for d in await session.scalars(
                    select(Department).where(Department.organization_id == user.organization_id)
                )
            }
            for grant in custom:
                if grant.boundary == "kb_document":
                    document = await session.scalar(
                        select(KBDocument)
                        .join(KBSpace, KBSpace.id == KBDocument.space_id)
                        .where(
                            KBDocument.id == grant.boundary_id,
                            KBDocument.organization_id == user.organization_id,
                            KBDocument.archived_at.is_(None),
                            KBSpace.archived_at.is_(None),
                            KBSpace.kind == KBSpaceKind.shared,
                        )
                    )
                    if document is not None:
                        result.custom_documents.append((document.space_id, document.path, grant.permissions))
                    continue
                for space in spaces:
                    matches_boundary = grant.boundary == "organization" or (
                        grant.boundary == "kb_space" and space.id == grant.boundary_id
                    )
                    if grant.boundary == "department":
                        root = (
                            departments_by_id.get(grant.boundary_id)
                            if grant.boundary_id is not None
                            else None
                        )
                        target = (
                            departments_by_id.get(space.department_id)
                            if space.department_id is not None
                            else None
                        )
                        matches_boundary = (
                            root is not None and target is not None and target.path.startswith(root.path)
                        )
                    if matches_boundary:
                        result.custom_space.setdefault(space.id, set()).update(grant.permissions)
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
    if space.id in who.foreign_personal:
        raise NotFoundError("Knowledge base not found")
    level = who.level(space.id)
    if not who.permits(space.id, Level.view) and space.id not in who.space_ids():
        raise NotFoundError("Knowledge base not found")
    if space.project_id is not None and required == Level.manage and space.id in who.project_managed_spaces:
        return space, level
    if required > Level.view and not who.permits(space.id, required):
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
    who = await principal(session, user)
    if document.space_id in who.foreign_personal:
        raise NotFoundError("Document not found")
    level = who.document_level(document)
    if not who.permits(document.space_id, Level.view, document.path):
        raise NotFoundError("Document not found")
    if not who.permits(document.space_id, required, document.path):
        raise ForbiddenError("Insufficient rights for this document")
    return document, level
