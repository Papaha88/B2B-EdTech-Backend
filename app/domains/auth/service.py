import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import OrganizationStatus, UserStatus
from app.db.models import Organization, User


async def load_active_user(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID
) -> User | None:
    return await session.scalar(
        select(User)
        .join(Organization, Organization.id == User.organization_id)
        .where(
            User.id == user_id,
            User.organization_id == organization_id,
            User.status == UserStatus.active,
            Organization.status == OrganizationStatus.active,
        )
    )
