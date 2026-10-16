"""User and employee endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, delete, get, patch, post
from litestar.connection import Request
from litestar.di import Provide
from litestar.params import Body, Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import (
    CsvImportJobDetailResponse,
    CsvImportJobResponse,
    InviteEmployeeRequest,
    PaginatedMyReviews,
    PaginatedUsers,
    MyReviewResponse,
    UpdateEmployeeRequest,
    UpdateMeRequest,
    UserResponse,
)
from app.auth.guards import load_user, require_admin
from app.auth.permissions import check_permission, grants_for
from app.events.outbox import emit_event
from app.infrastructure.config import get_settings
from app.infrastructure.db.engine import get_db_session
from app.users.models import User
from app.users.service import (
    create_csv_import_job,
    delete_employee,
    get_csv_import_job,
    get_employee,
    invite_employee,
    list_employees,
    update_employee,
    users_to_responses,
)


class MeController(Controller):
    path = "/me"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["me"]

    @get()
    async def get_me(self, session: AsyncSession, user: User) -> UserResponse:
        return (await users_to_responses(session, organization_id=user.organization_id, users=[user]))[0]

    @patch()
    async def patch_me(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[UpdateMeRequest, Body()],
    ) -> UserResponse:
        updated_fields: list[str] = []
        for field in ("first_name", "last_name", "position"):
            value = getattr(data, field)
            if value is not None:
                setattr(user, field, value)
                updated_fields.append(field)
        if updated_fields:
            await emit_event(
                session,
                event_type="user.updated",
                aggregate_type="user",
                aggregate_id=user.id,
                actor_id=user.id,
                organization_id=user.organization_id,
                payload={"fields": updated_fields},
            )
        return (await users_to_responses(session, organization_id=user.organization_id, users=[user]))[0]

    @get("/reviews")
    async def my_reviews(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> PaginatedMyReviews:
        from app.reviews.service import list_my_reviews

        items, total = await list_my_reviews(
            session,
            organization_id=user.organization_id,
            employee_id=user.id,
            limit=limit,
            offset=offset,
        )
        return PaginatedMyReviews(
            items=[MyReviewResponse(**item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        )


class EmployeesController(Controller):
    path = "/employees"
    dependencies = {"session": Provide(get_db_session), "user": Provide(load_user)}
    tags = ["employees"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
        department_id: Annotated[uuid.UUID | None, Parameter()] = None,
    ) -> PaginatedUsers:
        if user.role_code != "admin":
            from app.api.errors import AuthorizationError
            if department_id is None:
                raise AuthorizationError("A department scope is required")
            await check_permission(session, user, "employees:read:department", department_id=department_id)
        employees, total = await list_employees(
            session, organization_id=user.organization_id, limit=limit, offset=offset,
            department_id=department_id,
        )
        items = await users_to_responses(
            session, organization_id=user.organization_id, users=employees
        )
        return PaginatedUsers(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )

    @post()
    async def invite(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[InviteEmployeeRequest, Body()],
    ) -> UserResponse:
        await require_admin(user, session)
        employee, _token = await invite_employee(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            email=str(data.email),
            first_name=data.first_name,
            last_name=data.last_name,
            position=data.position,
            department=data.department,
            department_id=data.department_id,
        )
        return (await users_to_responses(session, organization_id=user.organization_id, users=[employee]))[0]

    @get("/{employee_id:uuid}")
    async def get_one(
        self, session: AsyncSession, employee_id: uuid.UUID, user: User
    ) -> UserResponse:
        employee = await get_employee(session, organization_id=user.organization_id, employee_id=employee_id)
        if user.role_code != "admin":
            await check_permission(session, user, "employees:read:department", department_id=employee.department_id)

        return (await users_to_responses(session, organization_id=user.organization_id, users=[employee]))[0]

    @patch("/{employee_id:uuid}")
    async def update(
        self,
        session: AsyncSession,
        employee_id: uuid.UUID,
        user: User,
        data: Annotated[UpdateEmployeeRequest, Body()],
    ) -> UserResponse:
        await require_admin(user, session)
        employee = await update_employee(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            employee_id=employee_id,
            fields=data.model_dump(exclude_unset=True),
        )
        return (await users_to_responses(session, organization_id=user.organization_id, users=[employee]))[0]

    @delete("/{employee_id:uuid}")
    async def remove(
        self,
        session: AsyncSession,
        employee_id: uuid.UUID,
        user: User,
    ) -> None:
        await require_admin(user, session)
        await delete_employee(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            employee_id=employee_id,
        )

    @post("/imports")
    async def import_csv(
        self, request: Request, session: AsyncSession, user: User
    ) -> CsvImportJobResponse:
        await require_admin(user, session)
        settings = get_settings()
        form = await request.form()
        upload = form.get("file")
        if upload is None:
            from app.api.errors import ValidationError

            raise ValidationError(
                "CSV file is required", errors=[{"field": "file", "code": "FILE_REQUIRED"}]
            )
        content = await upload.read()
        if len(content) > settings.csv_max_file_size_bytes:
            from app.api.errors import ValidationError

            raise ValidationError(
                "File is too large", errors=[{"field": "file", "code": "FILE_TOO_LARGE"}]
            )
        job = await create_csv_import_job(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            filename=upload.filename or "import.csv",
            content=content,
        )
        return CsvImportJobResponse.model_validate(job, from_attributes=True)

    @get("/imports/{job_id:uuid}")
    async def import_status(
        self, session: AsyncSession, job_id: uuid.UUID, user: User
    ) -> CsvImportJobDetailResponse:
        await require_admin(user, session)
        job, errors = await get_csv_import_job(
            session, organization_id=user.organization_id, job_id=job_id
        )
        return CsvImportJobDetailResponse(
            id=job.id,
            status=job.status,
            total_rows=job.total_rows,
            created_rows=job.created_rows,
            skipped_rows=job.skipped_rows,
            error_rows=job.error_rows,
            errors=errors,  # type: ignore[arg-type]
        )
