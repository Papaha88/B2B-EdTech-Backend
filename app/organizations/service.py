"""Organization registration and tenant services."""

from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ConflictError, NotFoundError
from app.auth.security import hash_password
from app.events.outbox import emit_event
from app.infrastructure.config import get_settings
from app.notifications.service import enqueue_email
from app.organizations.models import (
    Organization,
    Plan,
    Subscription,
    Workspace,
    WorkspaceMember,
)
from app.users.models import Role, User

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug or "org"


async def _unique_slug(session: AsyncSession, base: str) -> str:
    slug = base
    n = 1
    while True:
        existing = await session.execute(
            select(Organization).where(Organization.slug == slug)
        )
        if existing.scalar_one_or_none() is None:
            return slug
        n += 1
        slug = f"{base}-{n}"


async def ensure_default_plans(session: AsyncSession) -> None:
    """Seed roles and Free/Starter/Team plans if missing (idempotent)."""
    roles = [
        ("admin", "Organization administrator"),
        ("employee", "Employee learner"),
    ]
    for code, description in roles:
        result = await session.execute(select(Role).where(Role.code == code))
        if result.scalar_one_or_none() is None:
            session.add(Role(code=code, description=description))

    plans = [
        ("free", "Free", 25, 0),
        ("starter", "Starter", 100, 29),
        ("team", "Team", 500, 99),
    ]
    for code, name, max_employees, price in plans:
        result = await session.execute(select(Plan).where(Plan.code == code))
        if result.scalar_one_or_none() is None:
            session.add(
                Plan(code=code, name=name, max_employees=max_employees, price_monthly_usd=price)
            )
    await session.flush()


async def register_organization(
    session: AsyncSession,
    *,
    organization_name: str,
    admin_email: str,
    admin_password: str,
    admin_first_name: str,
    admin_last_name: str,
) -> tuple[Organization, User]:
    """Create org + workspace + admin + subscription in one transaction."""
    # Business-rule idempotency: no second admin/tenant for the same email.
    result = await session.execute(
        select(User).where(
            User.email == admin_email, User.role_code == "admin"
        )
    )
    if result.scalar_one_or_none() is not None:
        raise ConflictError("Registration with this email already exists")

    slug = await _unique_slug(session, slugify(organization_name))
    organization = Organization(name=organization_name, slug=slug)
    session.add(organization)
    await session.flush()

    workspace = Workspace(
        kind="organization", name=f"{organization_name} workspace", owner_organization_id=organization.id
    )
    session.add(workspace)
    await session.flush()

    # The owning organization is a member of its own workspace with full rights
    session.add(
        WorkspaceMember(
            workspace_id=workspace.id,
            organization_id=organization.id,
            can_read=True,
            can_write=True,
            can_assign=True,
        )
    )

    admin = User(
        organization_id=organization.id,
        email=admin_email,
        first_name=admin_first_name,
        last_name=admin_last_name,
        password_hash=hash_password(admin_password),
        status="active",
        role_code="admin",
    )
    session.add(admin)
    await session.flush()

    subscription = Subscription(organization_id=organization.id, plan_code="free")
    session.add(subscription)

    await emit_event(
        session,
        event_type="organization.created",
        aggregate_type="organization",
        aggregate_id=organization.id,
        actor_id=admin.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
        payload={"name": organization.name, "slug": organization.slug},
    )
    return organization, admin


async def get_organization(session: AsyncSession, organization_id: uuid.UUID) -> Organization:
    org = await session.get(Organization, organization_id)
    if org is None:
        raise NotFoundError("Organization not found")
    return org
