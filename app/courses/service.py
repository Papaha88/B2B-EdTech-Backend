"""Tenant-scoped course management."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ConflictError, NotFoundError
from app.events.outbox import emit_event
from app.lessons.models import Course, Lesson
from app.organizations.service import get_workspace_access, list_workspaces


async def create_course(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    title: str,
    description: str | None,
    workspace_id: uuid.UUID | None = None,
) -> Course:
    if workspace_id is not None:
        await get_workspace_access(
            session,
            organization_id=organization_id,
            workspace_id=workspace_id,
            permission="can_write",
        )
    course = Course(
        organization_id=organization_id,
        workspace_id=workspace_id,
        title=title,
        description=description,
        created_by=actor_id,
    )
    session.add(course)
    await session.flush()
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="course.created", target_type="course", target_id=course.id, workspace_id=workspace_id, changes={"title": title})
    await emit_event(
        session,
        event_type="course.created",
        aggregate_type="course",
        aggregate_id=course.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        payload={"title": title},
    )
    return course


async def list_courses(
    session: AsyncSession, *, organization_id: uuid.UUID, limit: int, offset: int,
    workspace_ids: list[uuid.UUID] | None = None,
) -> tuple[list[Course], int]:
    scoped_workspace_ids = workspace_ids
    visible_workspaces = await list_workspaces(session, organization_id=organization_id)
    visible_workspace_ids = [ws.id for ws in visible_workspaces]
    if scoped_workspace_ids is not None:
        visibility = [Course.organization_id == organization_id] if not scoped_workspace_ids else [Course.workspace_id.in_(scoped_workspace_ids)]
        base = select(Course).where(or_(*visibility))
    else:
        visible = [Course.organization_id == organization_id]
        if visible_workspace_ids:
            visible.append(Course.workspace_id.in_(visible_workspace_ids))
        base = select(Course).where(or_(*visible))
    total = (await session.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    result = await session.execute(base.order_by(Course.created_at, Course.id).limit(limit).offset(offset))
    return list(result.scalars()), total

async def get_course(
    session: AsyncSession, *, organization_id: uuid.UUID, course_id: uuid.UUID
) -> Course:
    course = await session.get(Course, course_id)
    if course is None:
        raise NotFoundError("Course not found")
    if course.organization_id == organization_id:
        return course
    if course.workspace_id is not None:
        await get_workspace_access(
            session,
            organization_id=organization_id,
            workspace_id=course.workspace_id,
            permission="can_read",
        )
        return course
    raise NotFoundError("Course not found")


async def update_course(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    course_id: uuid.UUID,
    fields: dict[str, Any],
) -> Course:
    course = await get_course(session, organization_id=organization_id, course_id=course_id)
    if course.organization_id != organization_id and course.workspace_id is not None:
        await get_workspace_access(
            session,
            organization_id=organization_id,
            workspace_id=course.workspace_id,
            permission="can_write",
        )
    before = {key: getattr(course, key) for key in ("title", "description") if key in fields}
    for key in ("title", "description"):
        if key in fields:
            setattr(course, key, fields[key])
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="course.updated", target_type="course", target_id=course.id, workspace_id=course.workspace_id, changes={"title": {"before": before.get("title"), "after": course.title}} if "title" in fields else {})
    await emit_event(
        session,
        event_type="course.updated",
        aggregate_type="course",
        aggregate_id=course.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=course.workspace_id,
        payload={"fields": sorted(fields)},
    )
    return course


async def delete_course(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    course_id: uuid.UUID,
) -> None:
    course = await get_course(session, organization_id=organization_id, course_id=course_id)
    if course.organization_id != organization_id and course.workspace_id is not None:
        await get_workspace_access(
            session,
            organization_id=organization_id,
            workspace_id=course.workspace_id,
            permission="can_write",
        )
    has_lessons = await session.execute(
        select(Lesson.id).where(Lesson.course_id == course.id).limit(1)
    )
    if has_lessons.scalar_one_or_none() is not None:
        raise ConflictError("A course with lessons cannot be deleted")
    from app.audit.service import record_action
    await record_action(session, organization_id=organization_id, actor_id=actor_id, action="course.deleted", target_type="course", target_id=course.id, workspace_id=course.workspace_id, changes={"title": course.title})
    await emit_event(
        session,
        event_type="course.deleted",
        aggregate_type="course",
        aggregate_id=course.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=course.workspace_id,
        payload={"title": course.title},
    )
    await session.delete(course)
