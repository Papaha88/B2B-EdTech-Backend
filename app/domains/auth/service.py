import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthenticationError, NotFoundError
from app.core.security import MAX_LINKED_ACCOUNTS, verify_password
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


async def credential_accounts(session: AsyncSession, email: str, password: str) -> list[Account]:
    """Accounts with this email in active organizations whose password matches, most recently used first."""
    rows = (
        await session.execute(
            select(User, Organization)
            .join(Organization, Organization.id == User.organization_id)
            .where(
                User.email == email.strip().lower(),
                User.password_hash.is_not(None),
                Organization.status == OrganizationStatus.active,
            )
            .order_by(User.last_login_at.desc().nulls_last(), Organization.name, Organization.id)
            .limit(MAX_LINKED_ACCOUNTS)
        )
    ).all()
    if not rows:
        await verify_password(None, password)
        return []
    return [
        Account(user=user, organization=org)
        for user, org in rows
        if await verify_password(user.password_hash, password)
    ]


def _active_ids(accounts: Sequence[Account]) -> tuple[uuid.UUID, ...]:
    return tuple(a.user.id for a in accounts if a.user.status == UserStatus.active)


async def sign_in(
    session: AsyncSession, email: str, password: str, organization_slug: str | None = None
) -> SignIn:
    """Email + password sign-in; without a slug the most recently used organization wins."""
    matches = await credential_accounts(session, email, password)
    scope = matches
    if organization_slug is not None:
        slug = organization_slug.strip().lower()
        scope = [a for a in matches if a.organization.slug == slug]
    if not scope:
        raise AuthenticationError("Invalid credentials")
    target = next((a.user for a in scope if a.user.status == UserStatus.active), None)
    if target is None:
        raise AuthenticationError("Account is not active")
    target.last_login_at = utcnow()
    await session.flush()
    return SignIn(user=target, linked=_active_ids(matches))


async def linked_after_password_set(session: AsyncSession, user: User, password: str) -> SignIn:
    """After registration/activation: link the person's other accounts that share this password."""
    user.last_login_at = utcnow()
    await session.flush()
    others = [a for a in await credential_accounts(session, user.email, password) if a.user.id != user.id]
    return SignIn(user=user, linked=(user.id, *_active_ids(others)))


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
