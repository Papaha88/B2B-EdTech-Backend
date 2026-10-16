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
from app.auth.permissions import check_permission, grants_for, effective_roles, ROLE_PERMISSIONS
from app.courses.service import (
    create_course,
    delete_course,
    get_course,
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
    }
    tags = ["courses"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
    ) -> PaginatedCourses:
        scoped_workspaces = None
        roles = await effective_roles(session, user)
        if "admin" not in roles:
            grants = await grants_for(session, user)
            if "methodist" in roles:
                await check_permission(session, user, "courses:manage")
            else:
                if not grants:
                    from app.api.errors import AuthorizationError
                    raise AuthorizationError("Course read access is not granted")
                scoped_grants = [g for g in grants if "courses:read" in (set(g.permissions or ()) | ROLE_PERMISSIONS.get(g.role_code, set()))]
                if not scoped_grants:
                    from app.api.errors import AuthorizationError
                    raise AuthorizationError("Course read access is not granted")
                scopes = {g.workspace_id for g in scoped_grants}
                scoped_workspaces = [] if None in scopes else list(scopes)
        courses, total = await list_courses(session, organization_id=user.organization_id, limit=limit, offset=offset, workspace_ids=scoped_workspaces)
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
    ) -> CourseResponse:
        if user.role_code != "admin":
            await check_permission(session, user, "courses:manage", workspace_id=data.workspace_id)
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
    ) -> CourseResponse:
        course = await get_course(session, organization_id=user.organization_id, course_id=course_id)
        if user.role_code != "admin":
            await check_permission(session, user, "courses:manage", workspace_id=course.workspace_id)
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
    ) -> None:
        await require_admin(user, session)
        await delete_course(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            course_id=course_id,
        )
