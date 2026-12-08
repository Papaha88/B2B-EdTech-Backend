import uuid
from datetime import datetime
from typing import Annotated, Any

import msgspec
from litestar import Controller, delete, get, patch, post
from litestar.params import Parameter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import admin_guard
from app.core.errors import ForbiddenError
from app.core.permissions import CurrentUser, check_permission, get_department
from app.core.schemas import Limit, NonEmptyStr255, Offset, OptText5000, Page, Schema
from app.db.base import DepartmentStatus
from app.db.models import Department, DepartmentMembership, User
from app.domains.departments import service
from app.domains.departments.memberships import add_membership, remove_membership
from app.domains.users.views import UserResponse, users_page


class DepartmentResponse(Schema, kw_only=True):
    id: uuid.UUID
    organization_id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    description: str | None
    head_user_id: uuid.UUID | None
    responsible_user_id: uuid.UUID | None
    knowledge_space_id: uuid.UUID | None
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
    description: OptText5000 = None
    head_user_id: uuid.UUID | None = None


class DepartmentRename(Schema, kw_only=True):
    name: NonEmptyStr255 | msgspec.UnsetType = msgspec.UNSET
    description: OptText5000 | msgspec.UnsetType = msgspec.UNSET
    head_user_id: uuid.UUID | None | msgspec.UnsetType = msgspec.UNSET


class DepartmentMove(Schema, kw_only=True):
    new_parent_id: uuid.UUID | None


class DepartmentMembershipResponse(Schema, kw_only=True):
    user_id: uuid.UUID
    department_id: uuid.UUID
    department_ids: list[uuid.UUID]
    departments: list[DepartmentMemberInfo]


class DepartmentMemberInfo(Schema, kw_only=True):
    id: uuid.UUID
    name: str
    path: str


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

    @get("/")
    async def list_departments(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        limit: Limit = 100,
        offset: Offset = 0,
        parent_id: uuid.UUID | None = None,
        include_archived: bool = False,
        search: Annotated[str | None, Parameter(max_length=255)] = None,
    ) -> Page[DepartmentResponse]:
        stmt = select(Department).where(Department.organization_id == current_user.organization_id)
        if not current_user.is_admin:
            accessible = await self._headed_department_ids(db_session, current_user)
            if not accessible:
                raise ForbiddenError("Administrator or department head access required")
            stmt = stmt.where(Department.id.in_(accessible))
            include_archived = False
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
        if not current_user.is_admin:
            accessible = await self._headed_department_ids(db_session, current_user)
            if not accessible:
                raise ForbiddenError("Administrator or department head access required")
            by_id: dict[uuid.UUID, dict[str, Any]] = {}

            def index(nodes: list[dict[str, Any]]) -> None:
                for node in nodes:
                    by_id[node["department"]["id"]] = node
                    index(node["children"])

            index(roots)

            def scoped(node: dict[str, Any]) -> dict[str, Any]:
                return {
                    "department": node["department"],
                    "children": [
                        scoped(child)
                        for child in node["children"]
                        if child["department"]["id"] in accessible
                    ],
                }

            roots = [
                scoped(node)
                for department_id, node in by_id.items()
                if department_id in accessible
                and node["department"]["parent_id"] not in accessible
            ]
        return msgspec.convert(roots, list[DepartmentTreeNode])

    @post("/", guards=[admin_guard])
    async def create(
        self, db_session: AsyncSession, current_user: CurrentUser, data: DepartmentCreate
    ) -> DepartmentResponse:
        dept = await service.create_department(
            db_session,
            current_user,
            data.name,
            data.parent_id,
            description=data.description,
            head_user_id=data.head_user_id,
        )
        return await _one(db_session, dept)

    @get("/{department_id:uuid}", guards=[admin_guard])
    async def get_one(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> DepartmentResponse:
        await self._authorize_department_read(db_session, current_user, department_id)
        return await _one(
            db_session, await get_department(db_session, current_user.organization_id, department_id)
        )

    @patch("/{department_id:uuid}", guards=[admin_guard])
    async def rename(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
        data: DepartmentRename,
    ) -> DepartmentResponse:
        dept = await service.update_metadata(
            db_session,
            current_user,
            department_id,
            {
                key: getattr(data, key)
                for key in data.__struct_fields__
                if getattr(data, key) is not msgspec.UNSET
            },
        )
        return await _one(db_session, dept)

    @post("/{department_id:uuid}/move", guards=[admin_guard], status_code=200)
    async def move(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
        data: DepartmentMove,
    ) -> DepartmentResponse:
        dept = await service.move_department(db_session, current_user, department_id, data.new_parent_id)
        return await _one(db_session, dept)

    @post("/{department_id:uuid}/archive", guards=[admin_guard], status_code=200)
    async def archive(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> DepartmentResponse:
        dept = await service.set_status(db_session, current_user, department_id, DepartmentStatus.archived)
        return await _one(db_session, dept)

    @post("/{department_id:uuid}/restore", guards=[admin_guard], status_code=200)
    async def restore(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> DepartmentResponse:
        dept = await service.set_status(db_session, current_user, department_id, DepartmentStatus.active)
        return await _one(db_session, dept)

    @delete("/{department_id:uuid}", guards=[admin_guard])
    async def remove(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> None:
        await service.delete_department(db_session, current_user, department_id)

    async def _authorize_membership_change(
        self, db_session: AsyncSession, current_user: CurrentUser, department_id: uuid.UUID
    ) -> Department:
        dept = await get_department(db_session, current_user.organization_id, department_id)
        if not current_user.is_admin and dept.head_user_id != current_user.id:
            raise ForbiddenError("Only the department head may manage its members")
        return dept

    async def _headed_department_ids(
        self, db_session: AsyncSession, current_user: CurrentUser
    ) -> set[uuid.UUID]:
        roots = list(
            await db_session.scalars(
                select(Department).where(
                    Department.organization_id == current_user.organization_id,
                    Department.head_user_id == current_user.id,
                )
            )
        )
        departments = await db_session.scalars(
            select(Department).where(Department.organization_id == current_user.organization_id)
        )
        root_paths = [root.path for root in roots]
        return {
            department.id
            for department in departments
            if any(department.path.startswith(path) for path in root_paths)
            or check_permission(
                current_user, "employees:read:department", department_path=department.path
            )
        }

    async def _authorize_department_read(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
    ) -> set[uuid.UUID]:
        if current_user.is_admin:
            return set()
        accessible = await self._headed_department_ids(db_session, current_user)
        if department_id not in accessible:
            raise ForbiddenError("Department is outside the caller's headed scope")
        return accessible

    async def _membership_response(
        self,
        db_session: AsyncSession,
        user: User,
        department_id: uuid.UUID,
        department_ids: set[uuid.UUID],
    ) -> DepartmentMembershipResponse:
        depts = await db_session.scalars(select(Department).where(Department.id.in_(department_ids)))
        return DepartmentMembershipResponse(
            user_id=user.id,
            department_id=department_id,
            department_ids=sorted(department_ids, key=str),
            departments=[
                DepartmentMemberInfo(id=d.id, name=d.name, path=d.path)
                for d in sorted(depts, key=lambda d: (d.path, d.id))
            ],
        )

    @post("/{department_id:uuid}/members/{user_id:uuid}")
    async def add_member(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> DepartmentMembershipResponse:
        await self._authorize_membership_change(db_session, current_user, department_id)
        user, ids = await add_membership(
            db_session, current_user.organization_id, department_id, user_id
        )
        return await self._membership_response(db_session, user, department_id, ids)

    @delete("/{department_id:uuid}/members/{user_id:uuid}", status_code=200)
    async def remove_member(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        department_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> DepartmentMembershipResponse:
        await self._authorize_membership_change(db_session, current_user, department_id)
        user, ids = await remove_membership(
            db_session, current_user.organization_id, department_id, user_id
        )
        return await self._membership_response(db_session, user, department_id, ids)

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
        await self._authorize_department_read(db_session, current_user, department_id)
        subtree_ids = select(Department.id).where(
            Department.organization_id == current_user.organization_id,
            Department.path.startswith(dept.path),
        )
        stmt = (
            select(User)
            .outerjoin(DepartmentMembership, DepartmentMembership.user_id == User.id)
            .where(
                User.organization_id == current_user.organization_id,
                (User.department_id.in_(subtree_ids))
                | (
                    (DepartmentMembership.organization_id == current_user.organization_id)
                    & DepartmentMembership.department_id.in_(subtree_ids)
                ),
            )
            .distinct()
            .order_by(User.created_at, User.id)
        )
        return await users_page(db_session, stmt, limit, offset)

    @get("/{department_id:uuid}/subtree", guards=[admin_guard])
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
