"""Organization registration and tenant services."""

from __future__ import annotations

import re
import uuid

from sqlalchemy import or_, select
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
    WorkspaceInvitation,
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

    subscription = Subscription(
        organization_id=organization.id,
        plan_code="free",
        status="active",
    )
    session.add(subscription)

    from app.audit.service import record_action
    await record_action(session, organization_id=organization.id, actor_id=admin.id, action="organization.created", target_type="organization", target_id=organization.id, workspace_id=workspace.id, changes={"name": organization.name})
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


async def list_workspaces(session: AsyncSession, *, organization_id: uuid.UUID) -> list[Workspace]:
    member_subquery = (
        select(WorkspaceMember.workspace_id)
        .where(WorkspaceMember.organization_id == organization_id, WorkspaceMember.can_read.is_(True))
        .subquery()
    )
    result = await session.execute(
        select(Workspace).where(
            or_(
                Workspace.owner_organization_id == organization_id,
                Workspace.id.in_(member_subquery),
            )
        )
    )
    return list(result.scalars().all())


async def get_workspace_access(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID,
    permission: str = "can_read",
) -> Workspace:
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None:
        raise NotFoundError("Workspace not found")
    if workspace.owner_organization_id == organization_id:
        return workspace

    membership_result = await session.execute(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.organization_id == organization_id,
        )
    )
    membership = membership_result.scalar_one_or_none()
    if membership is None or not getattr(membership, permission, False):
        raise NotFoundError("Workspace not found")
    return workspace


async def create_workspace(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
    name: str,
    kind: str = "cross_organization",
) -> Workspace:
    if actor_id is None:
        actor_id = organization_id
    if not name.strip():
        raise NotFoundError("Workspace not found")

    workspace = Workspace(
        kind=kind,
        name=name.strip(),
        owner_organization_id=organization_id,
    )
    session.add(workspace)
    await session.flush()
    session.add(
        WorkspaceMember(
            workspace_id=workspace.id,
            organization_id=organization_id,
            can_read=True,
            can_write=True,
            can_assign=True,
        )
    )
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="workspace.created", target_type="workspace", target_id=workspace.id, workspace_id=workspace.id, changes={"name": workspace.name})
    await emit_event(
        session,
        event_type="workspace.created",
        aggregate_type="workspace",
        aggregate_id=workspace.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=workspace.id,
        payload={"name": workspace.name, "kind": workspace.kind},
    )
    return workspace


async def delete_workspace(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> None:
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None or workspace.owner_organization_id != organization_id:
        raise NotFoundError("Workspace not found")
    name = workspace.name
    await session.delete(workspace)
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="workspace.deleted", target_type="workspace", target_id=workspace_id, workspace_id=workspace_id, changes={"name": name})
    await emit_event(
        session,
        event_type="workspace.deleted",
        aggregate_type="workspace",
        aggregate_id=workspace_id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        payload={"name": name},
    )


async def list_workspace_members(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> list[tuple[WorkspaceMember, str]]:
    await get_workspace_access(session, organization_id=organization_id, workspace_id=workspace_id)
    result = await session.execute(
        select(WorkspaceMember, Organization.name)
        .join(Organization, Organization.id == WorkspaceMember.organization_id)
        .where(WorkspaceMember.workspace_id == workspace_id)
    )
    return list(result.all())


async def add_organization_to_workspace(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID,
    target_organization_id: uuid.UUID,
    can_read: bool = True,
    can_write: bool = False,
    can_assign: bool = False,
) -> WorkspaceMember:
    if actor_id is None:
        actor_id = organization_id
    await get_workspace_access(session, organization_id=organization_id, workspace_id=workspace_id, permission="can_write")
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None or workspace.owner_organization_id != organization_id:
        raise NotFoundError("Workspace not found")

    existing = await session.execute(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.organization_id == target_organization_id,
        )
    )
    member = existing.scalar_one_or_none()
    if member is not None:
        before = {"can_read": member.can_read, "can_write": member.can_write, "can_assign": member.can_assign}
        member.can_read = can_read
        member.can_write = can_write
        member.can_assign = can_assign
        from app.audit.service import record_action
        await record_action(session, organization_id=organization_id, actor_id=actor_id, action="workspace.member_updated", target_type="workspace_member", target_id=member.id, workspace_id=workspace_id, metadata={"target_organization_id": str(target_organization_id), "before": before, "after": {"can_read": can_read, "can_write": can_write, "can_assign": can_assign}})
        await emit_event(
            session,
            event_type="workspace.member_updated",
            aggregate_type="workspace",
            aggregate_id=workspace.id,
            actor_id=actor_id,
            organization_id=organization_id,
            workspace_id=workspace.id,
            payload={
                "target_organization_id": str(target_organization_id),
                "can_read": can_read,
                "can_write": can_write,
                "can_assign": can_assign,
            },
        )
        return member

    member = WorkspaceMember(
        workspace_id=workspace_id,
        organization_id=target_organization_id,
        can_read=can_read,
        can_write=can_write,
        can_assign=can_assign,
    )
    session.add(member)
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="workspace.member_added", target_type="workspace_member", target_id=member.id, workspace_id=workspace_id, metadata={"target_organization_id": str(target_organization_id), "can_read": can_read, "can_write": can_write, "can_assign": can_assign})
    await emit_event(
        session,
        event_type="workspace.member_added",
        aggregate_type="workspace",
        aggregate_id=workspace.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=workspace.id,
        payload={
            "target_organization_id": str(target_organization_id),
            "can_read": can_read,
            "can_write": can_write,
            "can_assign": can_assign,
        },
    )
    return member


async def invite_organization_by_email(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    email: str,
    invited_by: uuid.UUID | None = None,
    organization_slug: str | None = None,
    ttl_hours: int = 72,
) -> WorkspaceInvitation:
    """Create a workspace invitation and enqueue an email with an accept link.

    The accept link contains a short token valid for ttl_hours. Downstream handlers
    should verify token and map to organization account on acceptance.
    """
    import secrets

    token = secrets.token_urlsafe(32)
    invitation = WorkspaceInvitation(
        workspace_id=workspace_id,
        email=email,
        invited_by=invited_by,
        token=token,
        status="pending",
    )
    session.add(invitation)
    await session.flush()

    # Enqueue email
    from app.notifications.service import enqueue_email

    accept_url = get_settings().public_base_url.rstrip("/") + f"/api/v1/workspaces/{workspace_id}/accept-invite?token={token}"
    await enqueue_email(
        session,
        recipient_email=email,
        template="workspace_invite",
        payload={"workspace_name": str(workspace_id), "accept_url": accept_url, "ttl_hours": ttl_hours},
        organization_id=None,
    )

    await emit_event(
        session,
        event_type="workspace.invited",
        aggregate_type="workspace",
        aggregate_id=workspace_id,
        actor_id=invited_by,
        organization_id=None,
        workspace_id=workspace_id,
        payload={"invitation_id": str(invitation.id), "email": email},
    )
    return invitation
