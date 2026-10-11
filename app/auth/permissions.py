"""Database-backed permission and scope checks for delegated roles."""
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AuthorizationError, NotFoundError
from app.departments.models import Department
from app.users.models import User, UserRoleAssignment
from app.organizations.models import WorkspaceMember

ROLE_PERMISSIONS = {
    "admin": {"*"},
    "employee": {"profile:read:self", "assignments:read:self", "lessons:take"},
    "methodist": {"lessons:manage", "courses:manage", "courses:read"},
    "department_manager": {"employees:read:department", "assignments:read:department", "analytics:read:department", "audit:read:department"},
    "observer": {"courses:read", "assignments:read", "analytics:read"},
}


async def grants_for(session: AsyncSession, user: User) -> list[UserRoleAssignment]:
    result = await session.execute(select(UserRoleAssignment).where(
        UserRoleAssignment.organization_id == user.organization_id,
        UserRoleAssignment.user_id == user.id,
    ))
    return list(result.scalars())


async def check_permission(
    session: AsyncSession,
    user: User,
    permission: str,
    *,
    department_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> None:
    if user.role_code == "admin":
        return
    grants = await grants_for(session, user)
    if user.role_code in {"employee", "methodist"} and permission in ROLE_PERMISSIONS.get(user.role_code, set()):
        if department_id is None and workspace_id is None:
            return
    for grant in grants:
        permissions = set(grant.permissions or ()) | ROLE_PERMISSIONS.get(grant.role_code, set())
        if permission not in permissions and "*" not in permissions:
            continue
        if grant.workspace_id is not None:
            if grant.workspace_id != workspace_id:
                continue
            membership = await session.execute(select(WorkspaceMember.id).where(WorkspaceMember.organization_id == user.organization_id, WorkspaceMember.workspace_id == grant.workspace_id, WorkspaceMember.can_read.is_(True)))
            if membership.scalar_one_or_none() is None:
                continue
        if grant.department_id is None:
            if department_id is None:
                return
            continue
        if department_id is None:
            continue
        scope = await session.get(Department, grant.department_id)
        target = await session.get(Department, department_id)
        if (scope and target and scope.organization_id == user.organization_id
                and target.organization_id == user.organization_id
                and target.path.startswith(scope.path)):
            return
    raise AuthorizationError("Insufficient permissions for requested scope")


async def check_department_scope(
    session: AsyncSession, user: User, permission: str, department_id: uuid.UUID
) -> Department:
    target = await session.get(Department, department_id)
    if target is None or target.organization_id != user.organization_id:
        raise NotFoundError("Department not found")
    await check_permission(session, user, permission, department_id=department_id)
    return target


async def effective_roles(session: AsyncSession, user: User) -> set[str]:
    roles = {user.role_code}
    roles.update(grant.role_code for grant in await grants_for(session, user) if grant.role_code != "admin")
    return roles
