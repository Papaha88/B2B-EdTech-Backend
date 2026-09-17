"""Department tree endpoints (admin only, tenant-scoped)."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, delete, get, patch, post
from litestar.di import Provide
from litestar.params import Body, Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import (
    CreateDepartmentRequest,
    DepartmentResponse,
    DepartmentTreeNode,
    MoveDepartmentRequest,
    PaginatedDepartments,
    PaginatedUsers,
    UpdateDepartmentRequest,
    UserResponse,
)
from app.auth.guards import load_user, require_admin
from app.departments.models import Department
from app.departments.service import (
    DepartmentCounters,
    archive_department,
    create_department,
    delete_department,
    get_department,
    get_subtree,
    get_tree,
    list_departments,
    list_subtree_employees,
    move_department,
    rename_department,
    restore_department,
)
from app.infrastructure.db.engine import get_db_session
from app.users.models import User
from app.users.service import users_to_responses


def _department_dto(
    department: Department, counters: DepartmentCounters
) -> DepartmentResponse:
    return DepartmentResponse(
        id=department.id,
        organization_id=department.organization_id,
        parent_id=department.parent_id,
        name=department.name,
        path=department.path,
        depth=department.depth,
        status=department.status,
        direct_employees=counters.direct_employees,
        subtree_employees=counters.subtree_employees,
        children_count=counters.children_count,
        created_at=department.created_at,
        updated_at=department.updated_at,
    )


def _tree_node(node: dict) -> DepartmentTreeNode:
    department, counters = node["department"]
    return DepartmentTreeNode(
        department=_department_dto(department, counters),
        children=[_tree_node(child) for child in node["children"]],
    )


class DepartmentsController(Controller):
    path = "/departments"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
        "_admin": Provide(require_admin),
    }
    tags = ["departments"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
        parent_id: Annotated[uuid.UUID | None, Parameter()] = None,
        include_archived: bool = False,
        search: Annotated[str | None, Parameter(max_length=255)] = None,
        _admin: None = None,
    ) -> PaginatedDepartments:
        items, total = await list_departments(
            session,
            organization_id=user.organization_id,
            limit=limit,
            offset=offset,
            parent_id=parent_id,
            include_archived=include_archived,
            search=search,
        )
        return PaginatedDepartments(
            items=[_department_dto(d, c) for d, c in items],
            total=total,
            limit=limit,
            offset=offset,
        )

    @get("/tree")
    async def tree(
        self, session: AsyncSession, user: User, _admin: None = None
    ) -> list[DepartmentTreeNode]:
        roots = await get_tree(session, organization_id=user.organization_id)
        return [_tree_node(node) for node in roots]

    @post()
    async def create(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[CreateDepartmentRequest, Body()],
        _admin: None = None,
    ) -> DepartmentResponse:
        department = await create_department(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            name=data.name,
            parent_id=data.parent_id,
        )
        return _department_dto(department, DepartmentCounters())

    @get("/{department_id:uuid}")
    async def get_one(
        self, session: AsyncSession, department_id: uuid.UUID, user: User, _admin: None = None
    ) -> DepartmentResponse:
        department, counters = await get_department(
            session, organization_id=user.organization_id, department_id=department_id
        )
        return _department_dto(department, counters)

    @patch("/{department_id:uuid}")
    async def update(
        self,
        session: AsyncSession,
        department_id: uuid.UUID,
        user: User,
        data: Annotated[UpdateDepartmentRequest, Body()],
        _admin: None = None,
    ) -> DepartmentResponse:
        department = await rename_department(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            department_id=department_id,
            name=data.name or "",
        )
        _, counters = await get_department(
            session, organization_id=user.organization_id, department_id=department_id
        )
        return _department_dto(department, counters)

    @post("/{department_id:uuid}/move")
    async def move(
        self,
        session: AsyncSession,
        department_id: uuid.UUID,
        user: User,
        data: Annotated[MoveDepartmentRequest, Body()],
        _admin: None = None,
    ) -> DepartmentResponse:
        department = await move_department(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            department_id=department_id,
            new_parent_id=data.new_parent_id,
        )
        _, counters = await get_department(
            session, organization_id=user.organization_id, department_id=department_id
        )
        return _department_dto(department, counters)

    @post("/{department_id:uuid}/archive")
    async def archive(
        self, session: AsyncSession, department_id: uuid.UUID, user: User, _admin: None = None
    ) -> DepartmentResponse:
        department = await archive_department(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            department_id=department_id,
        )
        _, counters = await get_department(
            session, organization_id=user.organization_id, department_id=department_id
        )
        return _department_dto(department, counters)

    @post("/{department_id:uuid}/restore")
    async def restore(
        self, session: AsyncSession, department_id: uuid.UUID, user: User, _admin: None = None
    ) -> DepartmentResponse:
        department = await restore_department(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            department_id=department_id,
        )
        _, counters = await get_department(
            session, organization_id=user.organization_id, department_id=department_id
        )
        return _department_dto(department, counters)

    @delete("/{department_id:uuid}")
    async def delete_one(
        self, session: AsyncSession, department_id: uuid.UUID, user: User, _admin: None = None
    ) -> None:
        await delete_department(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            department_id=department_id,
        )

    @get("/{department_id:uuid}/employees")
    async def employees(
        self,
        session: AsyncSession,
        department_id: uuid.UUID,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
        _admin: None = None,
    ) -> PaginatedUsers:
        employees, total = await list_subtree_employees(
            session,
            organization_id=user.organization_id,
            department_id=department_id,
            limit=limit,
            offset=offset,
        )
        items = await users_to_responses(
            session, organization_id=user.organization_id, users=employees
        )
        return PaginatedUsers(items=items, total=total, limit=limit, offset=offset)

    @get("/{department_id:uuid}/subtree")
    async def subtree(
        self,
        session: AsyncSession,
        department_id: uuid.UUID,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
        include_archived: bool = False,
        _admin: None = None,
    ) -> PaginatedDepartments:
        items, total = await get_subtree(
            session,
            organization_id=user.organization_id,
            department_id=department_id,
            limit=limit,
            offset=offset,
            include_archived=include_archived,
        )
        return PaginatedDepartments(
            items=[_department_dto(d, c) for d, c in items],
            total=total,
            limit=limit,
            offset=offset,
        )
