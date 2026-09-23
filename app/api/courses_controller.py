"""Course administration endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, delete, get, patch, post
from litestar.di import Provide
from litestar.params import Body, Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dtos import (
    CourseResponse,
    CreateCourseRequest,
    PaginatedCourses,
    UpdateCourseRequest,
)
from app.auth.guards import load_user, require_admin
from app.courses.service import (
    create_course,
    delete_course,
    list_courses,
    update_course,
)
from app.infrastructure.db.engine import get_db_session
from app.users.models import User


class CoursesController(Controller):
    path = "/courses"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
        "_admin": Provide(require_admin),
    }
    tags = ["courses"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
        _admin: None = None,
    ) -> PaginatedCourses:
        courses, total = await list_courses(
            session, organization_id=user.organization_id, limit=limit, offset=offset
        )
        return PaginatedCourses(
            items=[CourseResponse.model_validate(c, from_attributes=True) for c in courses],
            total=total,
            limit=limit,
            offset=offset,
        )

    @post()
    async def create(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[CreateCourseRequest, Body()],
        _admin: None = None,
    ) -> CourseResponse:
        course = await create_course(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            title=data.title,
            description=data.description,
            workspace_id=data.workspace_id,
        )
        return CourseResponse.model_validate(course, from_attributes=True)

    @patch("/{course_id:uuid}")
    async def update(
        self,
        session: AsyncSession,
        course_id: uuid.UUID,
        user: User,
        data: Annotated[UpdateCourseRequest, Body()],
        _admin: None = None,
    ) -> CourseResponse:
        course = await update_course(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            course_id=course_id,
            fields=data.model_dump(exclude_unset=True),
        )
        return CourseResponse.model_validate(course, from_attributes=True)

    @delete("/{course_id:uuid}")
    async def remove(
        self,
        session: AsyncSession,
        course_id: uuid.UUID,
        user: User,
        _admin: None = None,
    ) -> None:
        await delete_course(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            course_id=course_id,
        )
