"""Tenant-scoped course management."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ConflictError, NotFoundError
from app.events.outbox import emit_event
from app.lessons.models import Course, Lesson


async def create_course(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    title: str,
    description: str | None,
) -> Course:
    course = Course(
        organization_id=organization_id,
        title=title,
        description=description,
        created_by=actor_id,
    )
    session.add(course)
    await session.flush()
    await emit_event(
        session,
        event_type="course.created",
        aggregate_type="course",
        aggregate_id=course.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={"title": title},
    )
    return course


async def list_courses(
    session: AsyncSession, *, organization_id: uuid.UUID, limit: int, offset: int
) -> tuple[list[Course], int]:
    base = select(Course).where(Course.organization_id == organization_id)
    total = (await session.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    result = await session.execute(
        base.order_by(Course.created_at, Course.id).limit(limit).offset(offset)
    )
    return list(result.scalars()), total


async def get_course(
    session: AsyncSession, *, organization_id: uuid.UUID, course_id: uuid.UUID
) -> Course:
    result = await session.execute(
        select(Course).where(
            Course.id == course_id, Course.organization_id == organization_id
        )
    )
    course = result.scalar_one_or_none()
    if course is None:
        raise NotFoundError("Course not found")
    return course


async def update_course(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    course_id: uuid.UUID,
    fields: dict[str, Any],
) -> Course:
    course = await get_course(session, organization_id=organization_id, course_id=course_id)
    for key in ("title", "description"):
        if key in fields:
            setattr(course, key, fields[key])
    await emit_event(
        session,
        event_type="course.updated",
        aggregate_type="course",
        aggregate_id=course.id,
        actor_id=actor_id,
        organization_id=organization_id,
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
    has_lessons = await session.execute(
        select(Lesson.id).where(Lesson.course_id == course.id).limit(1)
    )
    if has_lessons.scalar_one_or_none() is not None:
        raise ConflictError("A course with lessons cannot be deleted")
    await emit_event(
        session,
        event_type="course.deleted",
        aggregate_type="course",
        aggregate_id=course.id,
        actor_id=actor_id,
        organization_id=organization_id,
        payload={"title": course.title},
    )
    await session.delete(course)
