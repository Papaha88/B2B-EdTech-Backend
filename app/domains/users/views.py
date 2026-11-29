import uuid
from typing import Any

import msgspec
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import BASE_PERMISSIONS, CurrentUser
from app.core.schemas import Page, Schema
from app.db.base import UserStatus
from app.db.models import User, Workspace
from app.domains.departments.service import name_paths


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


async def to_user_responses(session: AsyncSession, users: list[User]) -> list[UserResponse]:
    paths = await name_paths(session, {u.department_id for u in users if u.department_id})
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
    profile = await to_user_response(session, user)
    return MeResponse(
        **msgspec.structs.asdict(profile),
        roles=sorted(current_user.effective_roles),
        permissions=sorted(BASE_PERMISSIONS.get(user.role_code, frozenset())),
        grants=access,
    )


async def users_page(session: AsyncSession, stmt: Select[Any], limit: int, offset: int) -> Page[UserResponse]:
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    users = list(await session.scalars(stmt.limit(limit).offset(offset)))
    return Page(items=await to_user_responses(session, users), total=total or 0, limit=limit, offset=offset)
