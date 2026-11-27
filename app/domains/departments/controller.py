import uuid
from datetime import datetime
from typing import Annotated

from litestar import Controller, delete, get, patch, post
from litestar.params import Parameter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import admin_guard
from app.core.permissions import CurrentUser, get_department
from app.core.schemas import Limit, NonEmptyStr255, Offset, Page, Schema
from app.db.base import DepartmentStatus
from app.db.models import Department, User
from app.domains.departments import service
from app.domains.users.views import UserResponse, users_page


class DepartmentResponse(Schema, kw_only=True):
    id: uuid.UUID
    organization_id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    path: str
    depth: int
    status: DepartmentStatus
    direct_employees: int
    subtree_employees: int
    children_count: int
    created_at: datetime
    updated_at: datetime


class DepartmentTreeNode(Schema, kw_only=True):
    department: DepartmentResponse
    children: list[DepartmentTreeNode]


class DepartmentCreate(Schema, kw_only=True):
    name: NonEmptyStr255
    parent_id: uuid.UUID | None = None


class DepartmentRename(Schema, kw_only=True):
    name: NonEmptyStr255


class DepartmentMove(Schema, kw_only=True):
    new_parent_id: uuid.UUID | None


async def _one(session: AsyncSession, dept: Department) -> DepartmentResponse:
    counters = await service.compute_counters(session, dept.organization_id)
    return DepartmentResponse(**service.to_response(dept, counters))


async def _page(
    session: AsyncSession,
    org_id: uuid.UUID,
    stmt,
    limit: int,
    offset: int,  # noqa: ANN001
) -> Page[DepartmentResponse]:
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = list(await session.scalars(stmt.limit(limit).offset(offset)))
    counters = await service.compute_counters(session, org_id) if rows else {}
    return Page(
        items=[DepartmentResponse(**service.to_response(d, counters)) for d in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


class DepartmentController(Controller):
    path = "/departments"
    tags = ["Departments"]
    guards = [admin_guard]

    @get("/")
    async def list_departments(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        limit: Limit = 50,
        offset: Offset = 0,
        parent_id: uuid.UUID | None = None,
        include_archived: bool = False,
        search: Annotated[str | None, Parameter(max_length=255)] = None,
    ) -> Page[DepartmentResponse]:
        stmt = select(Department).where(Department.organization_id == current_user.organization_id)
        if parent_id:
            stmt = stmt.where(Department.parent_id == parent_id)
        if not include_archived:
            stmt = stmt.where(Department.status == DepartmentStatus.active)
        if search:
            stmt = stmt.where(Department.name.icontains(search, autoescape=True))
        stmt = stmt.order_by(Department.name, Department.id)
        return await _page(db_session, current_user.organization_id, stmt, limit, offset)

    @get("/tree")
    async def tree(self, db_session: AsyncSession, current_user: CurrentUser) -> list[DepartmentTreeNode]:
        import msgspec

        roots = await service.build_tree(db_session, current_user.organization_id)
        return msgspec.convert(roots, list[DepartmentTreeNode])

    @post("/")
    async def create(
        self, db_session: AsyncSession, current_user: CurrentUser, data: DepartmentCreate
    ) -> DepartmentResponse:
        dept = await service.create_department(db_session, current_user, data.name, data.parent_id)
        return await _one(db_session, dept)

    @get("/{department_id:uuid}")
    async def get_one(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> DepartmentResponse:
        return await _one(
            db_session, await get_department(db_session, current_user.organization_id, department_id)
        )

    @patch("/{department_id:uuid}")
    async def rename(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
        data: DepartmentRename,
    ) -> DepartmentResponse:
        dept = await service.rename_department(db_session, current_user, department_id, data.name)
        return await _one(db_session, dept)

    @post("/{department_id:uuid}/move", status_code=200)
    async def move(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
        data: DepartmentMove,
    ) -> DepartmentResponse:
        dept = await service.move_department(db_session, current_user, department_id, data.new_parent_id)
        return await _one(db_session, dept)

    @post("/{department_id:uuid}/archive", status_code=200)
    async def archive(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> DepartmentResponse:
        dept = await service.set_status(db_session, current_user, department_id, DepartmentStatus.archived)
        return await _one(db_session, dept)

    @post("/{department_id:uuid}/restore", status_code=200)
    async def restore(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> DepartmentResponse:
        dept = await service.set_status(db_session, current_user, department_id, DepartmentStatus.active)
        return await _one(db_session, dept)

    @delete("/{department_id:uuid}")
    async def remove(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> None:
        await service.delete_department(db_session, current_user, department_id)

    @get("/{department_id:uuid}/employees")
    async def employees(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
        limit: Limit = 20,
        offset: Offset = 0,
    ) -> Page[UserResponse]:
        dept = await get_department(db_session, current_user.organization_id, department_id)
        stmt = (
            select(User)
            .join(Department, Department.id == User.department_id)
            .where(
                User.organization_id == current_user.organization_id, Department.path.startswith(dept.path)
            )
            .order_by(User.created_at, User.id)
        )
        return await users_page(db_session, stmt, limit, offset)

    @get("/{department_id:uuid}/subtree")
    async def subtree(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
        limit: Limit = 50,
        offset: Offset = 0,
        include_archived: bool = False,
    ) -> Page[DepartmentResponse]:
        dept = await get_department(db_session, current_user.organization_id, department_id)
        stmt = select(Department).where(
            Department.organization_id == current_user.organization_id, Department.path.startswith(dept.path)
        )
        if not include_archived:
            stmt = stmt.where(Department.status == DepartmentStatus.active)
        stmt = stmt.order_by(Department.path, Department.id)
        return await _page(db_session, current_user.organization_id, stmt, limit, offset)
