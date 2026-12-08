import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthenticationError, NotFoundError
from app.core.security import verify_password
from app.db.base import OrganizationStatus, UserStatus, utcnow
from app.db.models import Organization, User


@dataclass(frozen=True, slots=True)
class Account:
    user: User
    organization: Organization


@dataclass(frozen=True, slots=True)
class SignIn:
    user: User
    linked: tuple[uuid.UUID, ...]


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


async def sign_in(
    session: AsyncSession, email: str, password: str, organization_slug: str | None = None
) -> SignIn:
    query = (
        select(User)
        .join(Organization, Organization.id == User.organization_id)
        .where(
            User.email == email.strip().lower(),
            Organization.status == OrganizationStatus.active,
        )
    )
    if organization_slug is not None:
        query = query.where(Organization.slug == organization_slug.strip().lower())
    user = await session.scalar(query)
    matches = await verify_password(user.password_hash if user else None, password)
    if user is None or not matches:
        raise AuthenticationError("Invalid credentials")
    if user.status != UserStatus.active:
        raise AuthenticationError("Account is not active")
    return await sign_in_user(session, user)


async def sign_in_user(session: AsyncSession, user: User) -> SignIn:
    user.last_login_at = utcnow()
    await session.flush()
    return SignIn(user=user, linked=(user.id,))


async def linked_accounts(session: AsyncSession, email: str, linked: Sequence[uuid.UUID]) -> list[Account]:
    """Active accounts from the token's linked set that still belong to the same email."""
    rows = (
        await session.execute(
            select(User, Organization)
            .join(Organization, Organization.id == User.organization_id)
            .where(
                User.id.in_(linked),
                User.email == email,
                User.status == UserStatus.active,
                Organization.status == OrganizationStatus.active,
            )
            .order_by(Organization.name, Organization.id)
        )
    ).all()
    return [Account(user=user, organization=org) for user, org in rows]


async def switch_organization(
    session: AsyncSession, email: str, linked: Sequence[uuid.UUID], organization_id: uuid.UUID
) -> User:
    target = next(
        (
            a.user
            for a in await linked_accounts(session, email, linked)
            if a.organization.id == organization_id
        ),
        None,
    )
    if target is None:
        raise NotFoundError("Organization is not available for this account")
    target.last_login_at = utcnow()
    await session.flush()
    return target
