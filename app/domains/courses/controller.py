"""Courses and the cross-organization catalog."""

import uuid
from datetime import datetime
from typing import Annotated, Any

import msgspec
from litestar import Controller, delete, get, patch, post
from litestar.params import Parameter
from sqlalchemy import ColumnElement, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import record_action
from app.core.auth import admin_guard
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, field_error
from app.core.events import emit_event
from app.core.permissions import (
    CurrentUser,
    get_workspace_access,
    readable_workspace_ids,
    require_permission,
)
from app.core.schemas import Limit, NonEmptyStr255, Offset, OptText5000, Page, Schema
from app.db.models import Course, Lesson


class CourseResponse(Schema, kw_only=True):
    id: uuid.UUID
    organization_id: uuid.UUID
    workspace_id: uuid.UUID | None
    title: str
    description: str | None
    created_at: datetime
    updated_at: datetime


class CourseCreate(Schema, kw_only=True):
    title: NonEmptyStr255
    description: OptText5000 = None
    workspace_id: uuid.UUID | None = None


class CourseUpdate(Schema, kw_only=True):
    title: NonEmptyStr255 | None = None
    description: Annotated[str, msgspec.Meta(max_length=5000)] | None | msgspec.UnsetType = msgspec.UNSET


def to_course(c: Course) -> CourseResponse:
    return CourseResponse(
        id=c.id,
        organization_id=c.organization_id,
        workspace_id=c.workspace_id,
        title=c.title,
        description=c.description,
        created_at=c.created_at,
        updated_at=c.updated_at,
    )


async def content_read_filter(
    session: AsyncSession, user: CurrentUser, model: Any, *, permission: str = "courses:read"
) -> ColumnElement[bool]:
    """WHERE-clause for courses/lessons visible to the user. Raises 403 without any read right."""
    if user.is_content_manager:
        ws_ids = await readable_workspace_ids(session, user.organization_id)
        return or_(model.organization_id == user.organization_id, model.workspace_id.in_(ws_ids))
    grants = user.grants_with(permission)
    if not grants:
        raise ForbiddenError("Insufficient permissions")
    clauses: list[ColumnElement[bool]] = []
    if any(g.workspace_id is None and g.department_id is None for g in grants):
        clauses.append(model.organization_id == user.organization_id)
    ws_ids = [g.workspace_id for g in grants if g.workspace_id]
    if ws_ids:
        clauses.append(model.workspace_id.in_(ws_ids))
    return or_(*clauses) if clauses else false()


async def get_course_for(
    session: AsyncSession, user: CurrentUser, course_id: uuid.UUID, right: str = "read"
) -> Course:
    course = await session.get(Course, course_id)
    if course is None:
        raise NotFoundError("Course not found")
    if right == "read":
        clause = await content_read_filter(session, user, Course)
        visible = await session.scalar(select(Course.id).where(Course.id == course.id, clause))
        if visible is None:
            raise NotFoundError("Course not found")
    if course.organization_id == user.organization_id:
        return course
    if course.workspace_id is None:
        raise NotFoundError("Course not found")
    try:
        await get_workspace_access(session, user.organization_id, course.workspace_id, right)  # type: ignore[arg-type]
    except NotFoundError:
        raise NotFoundError("Course not found") from None
    return course


async def _page(session: AsyncSession, stmt: Any, limit: int, offset: int) -> Page[CourseResponse]:
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = await session.scalars(stmt.limit(limit).offset(offset))
    return Page(items=[to_course(c) for c in rows], total=total or 0, limit=limit, offset=offset)


class CatalogController(Controller):
    path = "/catalog"
    tags = ["Courses"]

    @get("/")
    async def catalog(
        self,
        db_session: AsyncSession,
        current_user: CurrentUser,
        workspace_id: uuid.UUID | None = None,
        title: Annotated[str | None, Parameter(max_length=255)] = None,
        limit: Limit = 20,
        offset: Offset = 0,
    ) -> Page[CourseResponse]:
        ws_ids = await readable_workspace_ids(db_session, current_user.organization_id)
        stmt = select(Course).where(Course.workspace_id.is_not(None), Course.workspace_id.in_(ws_ids))
        if workspace_id:
            stmt = stmt.where(Course.workspace_id == workspace_id)
        if title:
            stmt = stmt.where(Course.title.icontains(title, autoescape=True))
        return await _page(db_session, stmt.order_by(Course.created_at, Course.id), limit, offset)


class CourseController(Controller):
    path = "/courses"
    tags = ["Courses"]

    @get("/{course_id:uuid}")
    async def get_course(
        self, db_session: AsyncSession, current_user: CurrentUser, course_id: uuid.UUID
    ) -> CourseResponse:
        course = await get_course_for(db_session, current_user, course_id, "read")
        return to_course(course)

    @get("/")
    async def list_courses(
        self, db_session: AsyncSession, current_user: CurrentUser, limit: Limit = 20, offset: Offset = 0
    ) -> Page[CourseResponse]:
        clause = await content_read_filter(db_session, current_user, Course)
        stmt = select(Course).where(clause).order_by(Course.created_at, Course.id)
        return await _page(db_session, stmt, limit, offset)

    @post("/")
    async def create(
        self, db_session: AsyncSession, current_user: CurrentUser, data: CourseCreate
    ) -> CourseResponse:
        await require_permission(db_session, current_user, "courses:manage", workspace_id=data.workspace_id)
        if data.workspace_id:
            await get_workspace_access(db_session, current_user.organization_id, data.workspace_id, "write")
        course = Course(
            id=uuid.uuid4(),
            organization_id=current_user.organization_id,
            workspace_id=data.workspace_id,
            title=data.title.strip(),
            description=data.description,
            created_by=current_user.id,
        )
        db_session.add(course)
        await db_session.flush()
        record_action(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="course.created",
            target_type="course",
            target_id=course.id,
            changes={"title": course.title},
            workspace_id=course.workspace_id,
        )
        emit_event(
            db_session,
            "course.created",
            aggregate_type="course",
            aggregate_id=course.id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            workspace_id=course.workspace_id,
            payload={"course_id": course.id},
        )
        return to_course(course)

    @patch("/{course_id:uuid}")
    async def update(
        self, db_session: AsyncSession, current_user: CurrentUser, course_id: uuid.UUID, data: CourseUpdate
    ) -> CourseResponse:
        course = await get_course_for(db_session, current_user, course_id, "write")
        await require_permission(db_session, current_user, "courses:manage", workspace_id=course.workspace_id)
        changed: list[str] = []
        changes: dict[str, Any] = {}
        if data.title is not None and data.title.strip() != course.title:
            changes["title"] = {"before": course.title, "after": data.title.strip()}
            course.title = data.title.strip()
            changed.append("title")
        if data.description is not msgspec.UNSET and data.description != course.description:
            course.description = data.description  # type: ignore[assignment]
            changed.append("description")
        if changed:
            await db_session.flush()
            record_action(
                db_session,
                organization_id=current_user.organization_id,
                actor_id=current_user.id,
                action="course.updated",
                target_type="course",
                target_id=course.id,
                changes=changes,
                workspace_id=course.workspace_id,
                metadata={"fields": changed},
            )
            emit_event(
                db_session,
                "course.updated",
                aggregate_type="course",
                aggregate_id=course.id,
                actor_id=current_user.id,
                organization_id=current_user.organization_id,
                workspace_id=course.workspace_id,
                payload={"course_id": course.id, "fields": changed},
            )
        return to_course(course)

    @delete("/{course_id:uuid}", guards=[admin_guard])
    async def remove(self, db_session: AsyncSession, current_user: CurrentUser, course_id: uuid.UUID) -> None:
        course = await db_session.get(Course, course_id)
        if course is None or course.organization_id != current_user.organization_id:
            raise NotFoundError("Course not found")
        if await db_session.scalar(select(Lesson.id).where(Lesson.course_id == course.id).limit(1)):
            raise ConflictError("Course has lessons", errors=[field_error("course_id", "COURSE_NOT_EMPTY")])
        await db_session.delete(course)
        await db_session.flush()
        record_action(
            db_session,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="course.deleted",
            target_type="course",
            target_id=course_id,
            changes={"title": course.title},
            workspace_id=course.workspace_id,
        )
        emit_event(
            db_session,
            "course.deleted",
            aggregate_type="course",
            aggregate_id=course_id,
            actor_id=current_user.id,
            organization_id=current_user.organization_id,
            workspace_id=course.workspace_id,
            payload={"course_id": course_id},
        )
