import uuid
from typing import Any

import msgspec
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import BASE_PERMISSIONS, CurrentUser
from app.core.schemas import Page, Schema
from app.db.base import DepartmentStatus, UserStatus
from app.db.models import Department, Project, ProjectMember, User, Workspace
from app.domains.departments.memberships import department_ids
from app.domains.departments.service import name_paths


class DepartmentMembershipView(Schema, kw_only=True):
    id: uuid.UUID
    name: str
    path: str
    head_user_id: uuid.UUID | None


class UserResponse(Schema, kw_only=True):
    id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    position: str | None
    status: UserStatus
    role_code: str
    department_id: uuid.UUID | None
    department_path: str | None
    department_ids: list[uuid.UUID]
    departments: list[DepartmentMembershipView]
    project_ids: list[uuid.UUID]


async def to_user_responses(session: AsyncSession, users: list[User]) -> list[UserResponse]:
    ids_by_user = {u.id: await department_ids(session, u) for u in users}
    all_ids = set().union(*ids_by_user.values()) if ids_by_user else set()
    departments: dict[uuid.UUID, DepartmentMembershipView] = {}
    if all_ids:
        rows = await session.scalars(select(Department).where(Department.id.in_(all_ids)))
        rows = list(rows)
        departments = {
            d.id: DepartmentMembershipView(
                id=d.id,
                name=d.name,
                path=d.path,
                head_user_id=d.head_user_id,
            )
            for d in rows
        }
    paths = await name_paths(session, {u.department_id for u in users if u.department_id})
    project_ids: dict[uuid.UUID, list[uuid.UUID]] = {user.id: [] for user in users}
    if users:
        rows = await session.execute(
            select(ProjectMember.user_id, Project.id)
            .join(Project, Project.id == ProjectMember.project_id)
            .where(
                ProjectMember.user_id.in_(project_ids),
                Project.organization_id == users[0].organization_id,
                Project.archived_at.is_(None),
            )
            .order_by(Project.name, Project.id)
        )
        for user_id, project_id in rows:
            project_ids[user_id].append(project_id)
    return [
        UserResponse(
            id=u.id,
            email=u.email,
            first_name=u.first_name,
            last_name=u.last_name,
            position=u.position,
            status=u.status,
            role_code=u.role_code,
            department_id=u.department_id,
            department_path=paths.get(u.department_id) if u.department_id else None,
            department_ids=sorted(ids_by_user[u.id], key=str),
            departments=[departments[i] for i in sorted(ids_by_user[u.id], key=str) if i in departments],
            project_ids=project_ids[u.id],
        )
        for u in users
    ]


async def to_user_response(session: AsyncSession, user: User) -> UserResponse:
    return (await to_user_responses(session, [user]))[0]


class AccessGrant(Schema, kw_only=True):
    """A delegated role in force for the caller, with its scope and the permissions it carries."""

    role_code: str
    department_id: uuid.UUID | None
    department_path: str | None
    workspace_id: uuid.UUID | None
    workspace_name: str | None
    permissions: list[str]


class MeResponse(UserResponse, kw_only=True):
    """The caller's profile plus what they may do: the client builds its navigation from this."""

    roles: list[str]
    permissions: list[str]
    grants: list[AccessGrant]
    headed_departments: list[DepartmentMembershipView]


async def to_me_response(session: AsyncSession, current_user: CurrentUser, user: User) -> MeResponse:
    """`current_user.grants` holds only grants that are in force, so nothing inert leaks into the answer."""
    grants = current_user.grants
    department_names = await name_paths(session, {g.department_id for g in grants if g.department_id})
    workspace_ids = {g.workspace_id for g in grants if g.workspace_id}
    workspace_names: dict[uuid.UUID, str] = {}
    if workspace_ids:
        rows = await session.execute(
            select(Workspace.id, Workspace.name).where(Workspace.id.in_(workspace_ids))
        )
        workspace_names = {workspace_id: name for workspace_id, name in rows.all()}
    access = [
        AccessGrant(
            role_code=g.role_code,
            department_id=g.department_id,
            department_path=department_names.get(g.department_id) if g.department_id else None,
            workspace_id=g.workspace_id,
            workspace_name=workspace_names.get(g.workspace_id) if g.workspace_id else None,
            permissions=sorted(g.all_permissions),
        )
        for g in grants
    ]
    access.sort(key=lambda a: (a.role_code, a.department_path or "", a.workspace_name or ""))
    headed_departments = [
        DepartmentMembershipView(
            id=department.id,
            name=department.name,
            path=department.path,
            head_user_id=department.head_user_id,
        )
        for department in await session.scalars(
            select(Department)
            .where(
                Department.organization_id == current_user.organization_id,
                Department.head_user_id == current_user.id,
                Department.status == DepartmentStatus.active,
            )
            .order_by(Department.path, Department.id)
        )
    ]
    profile = await to_user_response(session, user)
    return MeResponse(
        **msgspec.structs.asdict(profile),
        roles=sorted(current_user.effective_roles),
        permissions=sorted(BASE_PERMISSIONS.get(user.role_code, frozenset())),
        grants=access,
        headed_departments=headed_departments,
    )


async def users_page(session: AsyncSession, stmt: Select[Any], limit: int, offset: int) -> Page[UserResponse]:
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    users = list(await session.scalars(stmt.limit(limit).offset(offset)))
    return Page(items=await to_user_responses(session, users), total=total or 0, limit=limit, offset=offset)
