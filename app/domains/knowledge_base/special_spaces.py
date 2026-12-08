"""The personal space of every employee and the organization space with company-wide agent rules."""

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, field_error
from app.core.permissions import CurrentUser
from app.db.base import KBSpaceKind, UserStatus
from app.db.models import KBDocument, KBSpace, User
from app.domains.knowledge_base import access

PERSONAL_SPACE_NAME = "Личное"
ORGANIZATION_SPACE_NAME = "Организация"


async def _get_or_create(
    session: AsyncSession,
    organization_id: uuid.UUID,
    kind: KBSpaceKind,
    owner_id: uuid.UUID | None,
    name: str,
) -> KBSpace:
    where = [KBSpace.organization_id == organization_id, KBSpace.kind == kind]
    if kind == KBSpaceKind.personal:
        where.append(KBSpace.owner_user_id == owner_id)
    existing = await session.scalar(select(KBSpace).where(*where))
    if existing is not None:
        return existing
    conflict_columns = (
        ["organization_id", "owner_user_id"] if kind == KBSpaceKind.personal else ["organization_id"]
    )
    await session.execute(
        insert(KBSpace)
        .values(
            id=uuid.uuid4(),
            organization_id=organization_id,
            kind=kind,
            owner_user_id=owner_id,
            name=name,
            created_by=owner_id,
        )
        .on_conflict_do_nothing(index_elements=conflict_columns, index_where=KBSpace.kind == kind)
    )
    access.forget(session)
    space = await session.scalar(select(KBSpace).where(*where))
    if space is None:
        raise ConflictError("The space could not be created", code="SPACE_NOT_CREATED")
    return space


async def personal_space(session: AsyncSession, user: CurrentUser) -> KBSpace:
    return await _get_or_create(
        session, user.organization_id, KBSpaceKind.personal, user.id, PERSONAL_SPACE_NAME
    )


async def ensure_personal(session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID) -> KBSpace:
    return await _get_or_create(session, organization_id, KBSpaceKind.personal, user_id, PERSONAL_SPACE_NAME)


async def any_admin(session: AsyncSession, organization_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(
        select(User.id)
        .where(
            User.organization_id == organization_id,
            User.role_code == "admin",
            User.status == UserStatus.active,
        )
        .order_by(User.created_at)
        .limit(1)
    )


async def personal_space_of(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID
) -> KBSpace | None:
    return await session.scalar(
        select(KBSpace).where(
            KBSpace.organization_id == organization_id,
            KBSpace.kind == KBSpaceKind.personal,
            KBSpace.owner_user_id == user_id,
        )
    )


async def organization_space(session: AsyncSession, organization_id: uuid.UUID) -> KBSpace:
    return await _get_or_create(
        session, organization_id, KBSpaceKind.organization, None, ORGANIZATION_SPACE_NAME
    )


def conflict(detail: str, code: str) -> ConflictError:
    return ConflictError(detail, code=code, errors=[field_error(None, code, detail)])


def require_shared(space: KBSpace) -> None:
    """Access rules and responsible people exist only in shared spaces."""
    if space.kind == KBSpaceKind.personal:
        raise conflict("Access to a personal space cannot be shared", "PERSONAL_SPACE")
    if space.kind == KBSpaceKind.organization:
        raise conflict("Access to the organization space is fixed", "SYSTEM_SPACE")


async def require_shared_document(session: AsyncSession, document: KBDocument) -> None:
    space = await session.get(KBSpace, document.space_id)
    if space is not None:
        require_shared(space)


async def is_personal(session: AsyncSession, space_id: uuid.UUID) -> bool:
    kind = await session.scalar(select(KBSpace.kind).where(KBSpace.id == space_id))
    return kind == KBSpaceKind.personal
