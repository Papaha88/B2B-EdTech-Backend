import uuid
from datetime import datetime
from typing import Annotated, Any

import msgspec
from litestar import Controller, Request, delete, get, patch, post
from litestar.datastructures import UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import admin_guard
from app.core.errors import ForbiddenError, NotFoundError
from app.core.permissions import CurrentUser, get_department, require_permission
from app.core.schemas import Email, Limit, Name128, Offset, Page, Schema
from app.db.base import ImportStatus, UserStatus
from app.db.models import (
    CsvImportError,
    CsvImportJob,
    Department,
    Lesson,
    LessonReview,
    User,
    UserRoleAssignment,
)
from app.domains.users import csv_import, erasure, service
from app.domains.users.views import (
    MeResponse,
    UserResponse,
    to_me_response,
    to_user_response,
    users_page,
)

Position = Annotated[str, msgspec.Meta(max_length=128)]


class MeUpdate(Schema, kw_only=True):
    first_name: Name128 | None = None
    last_name: Name128 | None = None
    position: Position | None = None


class MeDelete(Schema, kw_only=True):
    password: Annotated[str, msgspec.Meta(min_length=1, max_length=128)]


class EmployeeCreate(Schema, kw_only=True):
    email: Email
    first_name: Name128
    last_name: Name128
    position: Position | None = None
    department_id: uuid.UUID | None = None
    department: Annotated[str, msgspec.Meta(max_length=2559)] | None = None


class EmployeeUpdate(Schema, kw_only=True):
    first_name: Name128 | None = None
    last_name: Name128 | None = None
    position: Position | None = None
    status: UserStatus | None = None
    # UNSET -> keep, None -> detach, uuid -> attach
    department_id: uuid.UUID | None | msgspec.UnsetType = msgspec.UNSET


class MyReview(Schema, kw_only=True):
    id: uuid.UUID
    lesson_id: uuid.UUID
    lesson_title: str
    rating: int
    comment: str | None
    created_at: datetime
    updated_at: datetime


class ImportJobResponse(Schema, kw_only=True):
    id: uuid.UUID
    status: ImportStatus
    total_rows: int
    created_rows: int
    skipped_rows: int
    error_rows: int


class ImportErrorItem(Schema, kw_only=True):
    row_number: int
    field: str | None
    error_code: str
    error_message: str


class ImportJobDetail(ImportJobResponse, kw_only=True):
    errors: list[ImportErrorItem]


class RoleGrantCreate(Schema, kw_only=True):
    role_code: Annotated[str, msgspec.Meta(min_length=1, max_length=32)]
    department_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    permissions: Annotated[list[str], msgspec.Meta(max_length=32)] = []


class RoleGrantResponse(Schema, kw_only=True):
    role_code: str
    department_id: uuid.UUID | None
    workspace_id: uuid.UUID | None
    permissions: list[str]


def _grant(g: UserRoleAssignment) -> RoleGrantResponse:
    return RoleGrantResponse(
        role_code=g.role_code,
        department_id=g.department_id,
        workspace_id=g.workspace_id,
        permissions=g.permissions,
    )


def _job(job: CsvImportJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "status": job.status,
        "total_rows": job.total_rows,
        "created_rows": job.created_rows,
        "skipped_rows": job.skipped_rows,
        "error_rows": job.error_rows,
    }


def _present(data: Schema) -> dict[str, Any]:
    return {f: getattr(data, f) for f in data.__struct_fields__ if getattr(data, f) is not msgspec.UNSET}


class MeController(Controller):
    path = "/me"
    tags = ["Me"]

    @get("/")
    async def get_me(self, db_session: AsyncSession, current_user: CurrentUser) -> MeResponse:
        user = await service.get_org_user(db_session, current_user.organization_id, current_user.id)
        return await to_me_response(db_session, current_user, user)

    @patch("/")
    async def update_me(
        self, db_session: AsyncSession, current_user: CurrentUser, data: MeUpdate
    ) -> MeResponse:
        user = await service.update_me(db_session, current_user, _present(data))
        return await to_me_response(db_session, current_user, user)

    @delete("/")
    async def delete_me(
        self, db_session: AsyncSession, current_user: CurrentUser, data: MeDelete
    ) -> None:
        await erasure.erase_account(db_session, current_user, data.password)

    @get("/reviews")
    async def my_reviews(
        self, db_session: AsyncSession, current_user: CurrentUser, limit: Limit = 20, offset: Offset = 0
    ) -> Page[MyReview]:
        base = (
            select(LessonReview, Lesson.title)
            .join(Lesson, Lesson.id == LessonReview.lesson_id)
            .where(
                LessonReview.employee_id == current_user.id,
                LessonReview.organization_id == current_user.organization_id,
            )
        )

        total = await db_session.scalar(select(func.count()).select_from(base.subquery()))
        rows = (
            await db_session.execute(
                base.order_by(LessonReview.created_at.desc(), LessonReview.id.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return Page(
            items=[
                MyReview(
                    id=r.id,
                    lesson_id=r.lesson_id,
                    lesson_title=title,
                    rating=r.rating,
                    comment=r.comment,
                    created_at=r.created_at,
                    updated_at=r.updated_at,
                )
                for r, title in rows
            ],
            total=total or 0,
            limit=limit,
            offset=offset,
        )


class EmployeeController(Controller):
    path = "/employees"
    tags = ["Employees"]

    @get("/")
    async def list_employees(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        limit: Limit = 20,
        offset: Offset = 0,
        department_id: uuid.UUID | None = None,
    ) -> Page[UserResponse]:
        if not current_user.is_admin:
            if department_id is None:
                raise ForbiddenError("department_id is required for scoped access")
            await require_permission(
                db_session, current_user, "employees:read:department", department_id=department_id
            )
        stmt = select(User).where(User.organization_id == current_user.organization_id)
        if department_id is not None:
            dept = await get_department(db_session, current_user.organization_id, department_id)
            stmt = stmt.join(Department, Department.id == User.department_id).where(
                Department.path.startswith(dept.path)
            )
        return await users_page(db_session, stmt.order_by(User.created_at, User.id), limit, offset)

    @post("/", guards=[admin_guard])
    async def invite(
        self, db_session: AsyncSession, current_user: CurrentUser, data: EmployeeCreate
    ) -> UserResponse:
        user = await service.invite_employee(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            email=data.email,
            first_name=data.first_name,
            last_name=data.last_name,
            position=data.position,
            department_id=data.department_id,
            department_path=data.department if data.department_id is None else None,
        )
        return await to_user_response(db_session, user)

    @get("/{employee_id:uuid}")
    async def get_employee(
        self, db_session: AsyncSession, current_user: CurrentUser, employee_id: uuid.UUID
    ) -> UserResponse:
        user = await service.get_org_user(db_session, current_user.organization_id, employee_id)
        if not current_user.is_admin:
            if user.department_id is None:
                raise NotFoundError("Employee not found")
            await require_permission(
                db_session, current_user, "employees:read:department", department_id=user.department_id
            )
        return await to_user_response(db_session, user)

    @patch("/{employee_id:uuid}", guards=[admin_guard])
    async def update_employee(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        employee_id: uuid.UUID,
        data: EmployeeUpdate,
    ) -> UserResponse:
        user = await service.update_employee(db_session, current_user, employee_id, _present(data))
        return await to_user_response(db_session, user)

    @delete("/{employee_id:uuid}", guards=[admin_guard])
    async def delete_employee(
        self, db_session: AsyncSession, current_user: CurrentUser, employee_id: uuid.UUID
    ) -> None:
        await service.delete_employee(db_session, current_user, employee_id)

    @post("/imports", guards=[admin_guard])
    async def start_import(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        request: Request[Any, Any, Any],
    ) -> ImportJobResponse:
        form = await request.form()
        upload = form.get("file")
        content: bytes | None = None
        filename: str | None = None
        if isinstance(upload, UploadFile):
            content = await upload.read()
            filename = upload.filename
        job = await csv_import.create_import_job(db_session, current_user, filename, content)
        return ImportJobResponse(**_job(job))

    @get("/imports/{job_id:uuid}", guards=[admin_guard])
    async def get_import(
        self, db_session: AsyncSession, current_user: CurrentUser, job_id: uuid.UUID
    ) -> ImportJobDetail:
        job = await db_session.scalar(
            select(CsvImportJob).where(
                CsvImportJob.id == job_id, CsvImportJob.organization_id == current_user.organization_id
            )
        )
        if job is None:
            raise NotFoundError("Import job not found")
        errors = await db_session.scalars(
            select(CsvImportError)
            .where(CsvImportError.job_id == job.id)
            .order_by(CsvImportError.row_number, CsvImportError.id)
        )
        return ImportJobDetail(
            **_job(job),
            errors=[
                ImportErrorItem(
                    row_number=e.row_number,
                    field=e.field,
                    error_code=e.error_code,
                    error_message=e.error_message,
                )
                for e in errors
            ],
        )

    @get("/{employee_id:uuid}/roles", guards=[admin_guard])
    async def list_roles(
        self, db_session: AsyncSession, current_user: CurrentUser, employee_id: uuid.UUID
    ) -> list[RoleGrantResponse]:
        user = await service.get_org_user(db_session, current_user.organization_id, employee_id)
        grants = await db_session.scalars(
            select(UserRoleAssignment)
            .where(UserRoleAssignment.user_id == user.id)
            .order_by(UserRoleAssignment.created_at, UserRoleAssignment.id)
        )
        return [_grant(g) for g in grants]

    @post("/{employee_id:uuid}/roles", guards=[admin_guard])
    async def assign_role(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        employee_id: uuid.UUID,
        data: RoleGrantCreate,
    ) -> RoleGrantResponse:
        grant = await service.assign_role(
            db_session,
            current_user,
            employee_id,
            role_code=data.role_code,
            department_id=data.department_id,
            workspace_id=data.workspace_id,
            permissions=data.permissions,
        )
        return _grant(grant)

    @delete("/{employee_id:uuid}/roles/{role_code:str}", guards=[admin_guard])
    async def revoke_role(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        employee_id: uuid.UUID,
        role_code: str,
        department_id: uuid.UUID | None = None,
        workspace_id: uuid.UUID | None = None,
    ) -> None:
        await service.revoke_role(
            db_session, current_user, employee_id, role_code, department_id, workspace_id
        )
