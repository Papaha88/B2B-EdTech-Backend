"""Knowledge bases (spaces), their access rules and responsible people."""

import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, ValidationError
from app.core.permissions import ROLE_CODES, CurrentUser
from app.db.base import CONTENT_DOCUMENT_KINDS, KBAccessLevel, KBSpaceKind, KBSubjectType, UserStatus, utcnow
from app.db.models import Department, KBAccessRule, KBDocument, KBResponsible, KBSpace, User
from app.domains.knowledge_base import access, special_spaces
from app.domains.knowledge_base.access import Level
from app.domains.knowledge_base.tracking import track


@dataclass(frozen=True, slots=True)
class Rule:
    subject_type: KBSubjectType
    subject_id: uuid.UUID | None
    subject_role: str | None
    level: KBAccessLevel


async def create(
    session: AsyncSession,
    user: CurrentUser,
    *,
    name: str,
    description: str | None,
    visibility: Literal["organization", "restricted"],
) -> KBSpace:
    if not (await access.principal(session, user)).can_create_spaces:
        raise ForbiddenError("Creating knowledge bases requires the kb:spaces:create permission")
    space = KBSpace(
        id=uuid.uuid4(),
        organization_id=user.organization_id,
        name=name.strip(),
        description=description,
        created_by=user.id,
    )
    session.add(space)
    await session.flush()
    session.add(
        KBAccessRule(
            id=uuid.uuid4(),
            organization_id=user.organization_id,
            space_id=space.id,
            subject_type=KBSubjectType.user,
            subject_id=user.id,
            level=KBAccessLevel.manage,
            created_by=user.id,
        )
    )
    if visibility == "organization":
        session.add(
            KBAccessRule(
                id=uuid.uuid4(),
                organization_id=user.organization_id,
                space_id=space.id,
                subject_type=KBSubjectType.all,
                level=KBAccessLevel.view,
                created_by=user.id,
            )
        )
    await session.flush()
    access.forget(session)
    track(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="kb.space.created",
        target_type="kb_space",
        target_id=space.id,
        payload={"space_id": space.id, "visibility": visibility},
        changes={"name": space.name},
    )
    return space


@dataclass(frozen=True, slots=True)
class SpaceItem:
    space: KBSpace
    level: Level
    capabilities: list[str]
    documents: int


async def list_visible(session: AsyncSession, user: CurrentUser) -> list[SpaceItem]:
    who = await access.principal(session, user)
    stmt = select(KBSpace).where(
        KBSpace.organization_id == user.organization_id, KBSpace.archived_at.is_(None)
    )
    if who.is_admin:
        stmt = stmt.where(KBSpace.id.not_in(who.foreign_personal)) if who.foreign_personal else stmt
    else:
        stmt = stmt.where(KBSpace.id.in_(who.space_ids()))
    spaces = list(await session.scalars(stmt.order_by(KBSpace.name, KBSpace.id)))
    counts = dict(
        (
            await session.execute(
                select(KBDocument.space_id, func.count())
                .where(
                    KBDocument.space_id.in_([s.id for s in spaces]),
                    KBDocument.archived_at.is_(None),
                    KBDocument.kind.in_(CONTENT_DOCUMENT_KINDS),
                    who.viewable(KBDocument.space_id, KBDocument.path),
                )
                .group_by(KBDocument.space_id)
            )
        ).all()
    )
    return [
        SpaceItem(
            space=s,
            level=who.level(s.id),
            capabilities=who.capabilities(s.id),
            documents=counts.get(s.id, 0),
        )
        for s in spaces
    ]


async def update(
    session: AsyncSession, user: CurrentUser, space: KBSpace, *, name: str | None, description: str | None
) -> None:
    before = space.name
    if name is not None:
        space.name = name.strip()
    if description is not None:
        space.description = description or None
    await session.flush()
    track(
        session,
        organization_id=space.organization_id,
        actor_id=user.id,
        action="kb.space.updated",
        target_type="kb_space",
        target_id=space.id,
        payload={"space_id": space.id},
        changes={"name": {"before": before, "after": space.name}},
        private=space.kind == KBSpaceKind.personal,
    )


async def archive(session: AsyncSession, user: CurrentUser, space: KBSpace) -> None:
    special_spaces.require_shared(space)
    space.archived_at = utcnow()
    await session.flush()
    track(
        session,
        organization_id=space.organization_id,
        actor_id=user.id,
        action="kb.space.archived",
        target_type="kb_space",
        target_id=space.id,
        payload={"space_id": space.id},
        changes={"name": space.name},
    )


# ------------------------------------------------------------------ access rules


async def _check_subjects(session: AsyncSession, organization_id: uuid.UUID, rules: list[Rule]) -> None:
    users = {r.subject_id for r in rules if r.subject_type == KBSubjectType.user and r.subject_id}
    departments = {r.subject_id for r in rules if r.subject_type == KBSubjectType.department and r.subject_id}
    if users:
        found = set(
            await session.scalars(
                select(User.id).where(User.id.in_(users), User.organization_id == organization_id)
            )
        )
        if found != users:
            raise ValidationError.single("rules", "UNKNOWN_USER", "Some users do not exist")
    if departments:
        found = set(
            await session.scalars(
                select(Department.id).where(
                    Department.id.in_(departments), Department.organization_id == organization_id
                )
            )
        )
        if found != departments:
            raise ValidationError.single("rules", "UNKNOWN_DEPARTMENT", "Some departments do not exist")
    for rule in rules:
        if rule.subject_type == KBSubjectType.role and rule.subject_role not in ROLE_CODES:
            raise ValidationError.single("rules", "UNKNOWN_ROLE", "Unknown role")
        if (rule.subject_type in (KBSubjectType.user, KBSubjectType.department)) != (
            rule.subject_id is not None
        ):
            raise ValidationError.single(
                "rules", "INVALID_SUBJECT", "subject_id is required for users/departments"
            )


async def list_rules(
    session: AsyncSession, space: KBSpace, document: KBDocument | None = None
) -> list[KBAccessRule]:
    stmt = select(KBAccessRule).where(KBAccessRule.space_id == space.id)
    stmt = stmt.where(
        KBAccessRule.document_id.is_(None) if document is None else KBAccessRule.document_id == document.id
    )
    return list(await session.scalars(stmt.order_by(KBAccessRule.created_at, KBAccessRule.id)))


async def replace_rules(
    session: AsyncSession,
    user: CurrentUser,
    space: KBSpace,
    rules: list[Rule],
    document: KBDocument | None = None,
) -> list[KBAccessRule]:
    """Replace the rules of the space (or of a document subtree). The editor keeps `manage` rights."""
    special_spaces.require_shared(space)
    if space.project_id is not None:
        raise ForbiddenError("Project knowledge-base access is managed per project member")
    who = await access.principal(session, user)
    if who.level(space.id, document.path if document else None) < Level.manage:
        raise ForbiddenError("Custom management does not delegate legacy ACL authority")
    await _check_subjects(session, space.organization_id, rules)
    unique = {(r.subject_type, r.subject_id, r.subject_role): r for r in rules}
    await session.execute(
        delete(KBAccessRule).where(
            KBAccessRule.space_id == space.id,
            KBAccessRule.document_id.is_(None)
            if document is None
            else KBAccessRule.document_id == document.id,
        )
    )
    for rule in unique.values():
        session.add(
            KBAccessRule(
                id=uuid.uuid4(),
                organization_id=space.organization_id,
                space_id=space.id,
                document_id=document.id if document else None,
                subject_type=rule.subject_type,
                subject_id=rule.subject_id,
                subject_role=rule.subject_role if rule.subject_type == KBSubjectType.role else None,
                level=rule.level,
                created_by=user.id,
            )
        )
    await session.flush()
    access.forget(session)
    who = await access.principal(session, user)
    if who.level(space.id, document.path if document else None) < Level.manage:
        raise ValidationError.single("rules", "SELF_LOCKOUT", "You would lose the right to manage access")
    track(
        session,
        organization_id=space.organization_id,
        actor_id=user.id,
        action="kb.document.access_changed" if document else "kb.space.access_changed",
        target_type="kb_document" if document else "kb_space",
        target_id=document.id if document else space.id,
        payload={
            "space_id": space.id,
            "document_id": document.id if document else None,
            "rules": len(unique),
        },
    )
    return await list_rules(session, space, document)


# ------------------------------------------------------------------ responsible people


async def list_responsibles(
    session: AsyncSession, space: KBSpace, document: KBDocument | None = None
) -> list[User]:
    stmt = (
        select(User)
        .join(KBResponsible, KBResponsible.user_id == User.id)
        .where(
            KBResponsible.space_id == space.id,
            KBResponsible.document_id.is_(None)
            if document is None
            else KBResponsible.document_id == document.id,
        )
        .order_by(User.last_name, User.first_name, User.id)
    )
    return list(await session.scalars(stmt))


async def replace_responsibles(
    session: AsyncSession,
    user: CurrentUser,
    space: KBSpace,
    user_ids: list[uuid.UUID],
    document: KBDocument | None = None,
) -> list[User]:
    special_spaces.require_shared(space)
    if space.project_id is not None:
        raise ForbiddenError("Project knowledge-base approval is managed per project member")
    who = await access.principal(session, user)
    if not who.permits(space.id, Level.manage, document.path if document else None):
        raise ForbiddenError("Custom management does not delegate approval authority")
    wanted = set(user_ids)
    if wanted:
        found = set(
            await session.scalars(
                select(User.id).where(User.id.in_(wanted), User.organization_id == space.organization_id)
            )
        )
        if found != wanted:
            raise ValidationError.single("user_ids", "UNKNOWN_USER", "Some users do not exist")
    await session.execute(
        delete(KBResponsible).where(
            KBResponsible.space_id == space.id,
            KBResponsible.document_id.is_(None)
            if document is None
            else KBResponsible.document_id == document.id,
        )
    )
    for user_id in wanted:
        session.add(
            KBResponsible(
                id=uuid.uuid4(),
                organization_id=space.organization_id,
                space_id=space.id,
                document_id=document.id if document else None,
                user_id=user_id,
                created_by=user.id,
            )
        )
    await session.flush()
    access.forget(session)
    track(
        session,
        organization_id=space.organization_id,
        actor_id=user.id,
        action="kb.document.access_changed" if document else "kb.space.access_changed",
        target_type="kb_document" if document else "kb_space",
        target_id=document.id if document else space.id,
        payload={
            "space_id": space.id,
            "document_id": document.id if document else None,
            "responsible_ids": [str(u) for u in sorted(wanted)],
        },
    )
    return await list_responsibles(session, space, document)


async def effective_responsibles(session: AsyncSession, document: KBDocument) -> list[uuid.UUID]:
    """The nearest responsible people: the document, then its ancestors, then the space (active users)."""
    chain = [uuid.UUID(p) for p in document.path.strip("/").split("/") if p]
    rows = (
        await session.execute(
            select(KBResponsible.document_id, KBResponsible.user_id)
            .join(User, User.id == KBResponsible.user_id)
            .where(
                KBResponsible.space_id == document.space_id,
                User.status == UserStatus.active,
            )
        )
    ).all()
    by_scope: dict[uuid.UUID | None, list[uuid.UUID]] = {}
    for scope, user_id in rows:
        by_scope.setdefault(scope, []).append(user_id)
    for scope in [*reversed(chain), None]:
        if by_scope.get(scope):
            return sorted(by_scope[scope])
    return []
