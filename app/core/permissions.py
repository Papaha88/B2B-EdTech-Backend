"""RBAC + ABAC: base role permissions, delegated grants, department/workspace scopes."""

import uuid
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, NotFoundError
from app.db.base import DepartmentStatus
from app.db.models import Department, Workspace, WorkspaceMember

ROLE_CODES = ("admin", "employee", "methodist", "department_manager", "observer")
ROLE_NAMES = {
    "admin": "Administrator",
    "employee": "Employee",
    "methodist": "Methodist",
    "department_manager": "Department manager",
    "observer": "Observer",
}

BASE_PERMISSIONS: dict[str, frozenset[str]] = {
    "admin": frozenset({"*"}),
    "employee": frozenset({"profile:read:self", "assignments:read:self", "lessons:take"}),
    # Content managers publish their own work and see answer keys (spec §12.10).
    "methodist": frozenset(
        {"lessons:manage", "lessons:publish", "courses:manage", "courses:read", "kb:spaces:create"}
    ),
    "department_manager": frozenset(
        {
            "employees:read:department",
            "assignments:read:department",
            "analytics:read:department",
            "audit:read:department",
        }
    ),
    "observer": frozenset({"courses:read", "assignments:read", "analytics:read"}),
}

GRANTABLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "employee": frozenset(),
    "methodist": frozenset(
        {
            "lessons:manage",
            "courses:manage",
            "lessons:publish",
            "notification_templates:manage",
            "kb:spaces:create",
        }
    ),
    "department_manager": frozenset(
        {
            "kb:spaces:create",
            "assignments:create:department",
            "employees:read:department",
            "assignments:read:department",
            "analytics:read:department",
            "audit:read:department",
        }
    ),
    "observer": frozenset({"courses:read", "assignments:read", "analytics:read"}),
}


@dataclass(frozen=True, slots=True)
class Grant:
    role_code: str
    department_id: uuid.UUID | None
    department_path: str | None
    workspace_id: uuid.UUID | None
    permissions: frozenset[str]

    @property
    def all_permissions(self) -> frozenset[str]:
        return self.permissions | BASE_PERMISSIONS.get(self.role_code, frozenset())


@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: uuid.UUID
    organization_id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    role_code: str
    department_id: uuid.UUID | None
    grants: tuple[Grant, ...] = field(default_factory=tuple)

    @property
    def is_admin(self) -> bool:
        return self.role_code == "admin"

    @property
    def effective_roles(self) -> frozenset[str]:
        return frozenset({self.role_code} | {g.role_code for g in self.grants if g.role_code != "admin"})

    @property
    def is_content_manager(self) -> bool:
        """admin or methodist (primary role or any methodist grant)."""
        return self.is_admin or "methodist" in self.effective_roles

    @property
    def is_plain_employee(self) -> bool:
        return self.role_code == "employee" and not ({"admin", "methodist"} & self.effective_roles)

    def grants_with(self, permission: str) -> list[Grant]:
        return [g for g in self.grants if permission in g.all_permissions]


def check_permission(
    user: CurrentUser,
    permission: str,
    *,
    department_path: str | None = None,
    workspace_id: uuid.UUID | None = None,
    own_workspace: bool = False,
) -> bool:
    """Pure permission check. `department_path` is the target department's path when a scope is requested."""
    if user.is_admin:
        return True
    department_requested = department_path is not None
    if (
        user.role_code in BASE_PERMISSIONS
        and permission in BASE_PERMISSIONS[user.role_code]
        and not department_requested
        and (workspace_id is None or own_workspace)
    ):
        return True
    for grant in user.grants:
        if permission not in grant.all_permissions:
            continue
        if grant.workspace_id is not None:
            if grant.workspace_id != workspace_id:
                continue
        elif workspace_id is not None and not own_workspace:
            continue
        if grant.department_id is None:
            if department_requested:
                continue
        elif not (department_requested and department_path.startswith(grant.department_path or "\0")):
            continue
        return True
    return False


# --------------------------------------------------------------------- DB-backed helpers


async def get_department(
    session: AsyncSession, organization_id: uuid.UUID, department_id: uuid.UUID
) -> Department:
    dept = await session.scalar(
        select(Department).where(
            Department.id == department_id, Department.organization_id == organization_id
        )
    )
    if dept is None:
        raise NotFoundError("Department not found", code="DEPARTMENT_NOT_FOUND")
    return dept


async def get_active_department(
    session: AsyncSession,
    organization_id: uuid.UUID,
    department_id: uuid.UUID,
    field_name: str = "department_id",
) -> Department:
    from app.core.errors import ConflictError, field_error

    dept = await get_department(session, organization_id, department_id)
    if dept.status != DepartmentStatus.active:
        raise ConflictError(
            "Department is archived",
            code="DEPARTMENT_ARCHIVED",
            errors=[field_error(field_name, "DEPARTMENT_ARCHIVED")],
        )
    return dept


async def require_permission(
    session: AsyncSession,
    user: CurrentUser,
    permission: str,
    *,
    department_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> None:
    if user.is_admin:
        return
    department_path = None
    if department_id is not None:
        department_path = (await get_department(session, user.organization_id, department_id)).path
    own_workspace = False
    if workspace_id is not None:
        owner = await session.scalar(
            select(Workspace.owner_organization_id).where(Workspace.id == workspace_id)
        )
        own_workspace = owner == user.organization_id
    if not check_permission(
        user,
        permission,
        department_path=department_path,
        workspace_id=workspace_id,
        own_workspace=own_workspace,
    ):
        raise ForbiddenError("Insufficient permissions")


WorkspaceRight = Literal["read", "write", "assign"]


async def get_workspace_access(
    session: AsyncSession, organization_id: uuid.UUID, workspace_id: uuid.UUID, right: WorkspaceRight = "read"
) -> Workspace:
    """Owner has every right; members need the matching flag. Otherwise uniform 404."""
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None:
        raise NotFoundError("Workspace not found")
    if workspace.owner_organization_id == organization_id:
        return workspace
    member = await session.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.organization_id == organization_id
        )
    )
    allowed = (
        member is not None
        and {
            "read": member.can_read,
            "write": member.can_write,
            "assign": member.can_assign,
        }[right]
    )
    if not allowed:
        raise NotFoundError("Workspace not found")
    return workspace


async def readable_workspace_ids(session: AsyncSession, organization_id: uuid.UUID) -> list[uuid.UUID]:
    rows = await session.scalars(
        select(Workspace.id)
        .outerjoin(
            WorkspaceMember,
            (WorkspaceMember.workspace_id == Workspace.id)
            & (WorkspaceMember.organization_id == organization_id),
        )
        .where(or_(Workspace.owner_organization_id == organization_id, WorkspaceMember.can_read.is_(True)))
    )
    return list(rows)


async def has_workspace_right(
    session: AsyncSession, organization_id: uuid.UUID, workspace_id: uuid.UUID, right: WorkspaceRight
) -> bool:
    try:
        await get_workspace_access(session, organization_id, workspace_id, right)
    except NotFoundError:
        return False
    return True
