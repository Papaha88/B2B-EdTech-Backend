"""Assignment lifecycle and access rules."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ConflictError, NotFoundError, ValidationError
from app.assignments.models import Assignment
from app.events.outbox import emit_event
from app.lessons.models import Lesson, LessonVersion
from app.notifications.service import enqueue_email
from app.users.models import User


async def create_assignments(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID,
    employee_ids: list[uuid.UUID],
    due_at: datetime | None,
    is_required: bool,
) -> list[Assignment]:
    """Assign a published lesson version to employees transactionally."""
    lesson = await session.get(Lesson, lesson_id)
    if lesson is None or lesson.organization_id != organization_id:
        raise NotFoundError("Lesson not found")
    if lesson.status != "published" or lesson.current_version_id is None:
        raise ValidationError(
            "Only published lessons can be assigned",
            errors=[{"field": "lesson_id", "code": "LESSON_NOT_PUBLISHED"}],
        )

    # Verify all employees belong to the same tenant before writing anything
    employees_result = await session.execute(
        select(User).where(
            User.organization_id == organization_id, User.id.in_(employee_ids)
        )
    )
    employees = {u.id: u for u in employees_result.scalars()}
    missing = set(employee_ids) - set(employees)
    if missing:
        raise ValidationError(
            "Some employees were not found in this organization",
            errors=[{"field": "employee_ids", "code": "EMPLOYEE_NOT_FOUND"}],
        )
    inactive = [employee.id for employee in employees.values() if employee.status != "active"]
    if inactive:
        raise ValidationError(
            "Some employees are not active",
            errors=[{"field": "employee_ids", "code": "EMPLOYEE_NOT_ACTIVE"}],
        )

    created: list[Assignment] = []
    for employee_id in employee_ids:
        employee = employees[employee_id]
        existing = await session.execute(
            select(Assignment).where(
                Assignment.employee_id == employee_id,
                Assignment.lesson_id == lesson_id,
                Assignment.lesson_version_id == lesson.current_version_id,
            )
        )
        if existing.scalar_one_or_none() is not None:
            continue  # idempotent: skip duplicates

        assignment = Assignment(
            organization_id=organization_id,
            employee_id=employee_id,
            lesson_id=lesson_id,
            lesson_version_id=lesson.current_version_id,
            assigned_by=actor_id,
            due_at=due_at,
            is_required=is_required,
            status="assigned",
        )
        session.add(assignment)
        await session.flush()  # assign id before emitting the event
        created.append(assignment)

        await enqueue_email(
            session,
            recipient_email=employee.email,
            template="assignment_created",
            payload={
                "first_name": employee.first_name,
                "lesson_title": lesson.title,
                "due_at": str(due_at or "no deadline"),
                "is_required": "yes" if is_required else "no",
            },
            organization_id=organization_id,
        )
        await emit_event(
            session,
            event_type="assignment.created",
            aggregate_type="assignment",
            aggregate_id=assignment.id,
            actor_id=actor_id,
            organization_id=organization_id,
            payload={
                "lesson_id": str(lesson_id),
                "employee_id": str(employee_id),
                "is_required": is_required,
            },
        )
    await session.flush()
    return created


async def list_assignments(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID | None,
    limit: int,
    offset: int,
) -> tuple[list[Assignment], int]:
    query = select(Assignment).where(Assignment.organization_id == organization_id)
    count_query = (
        select(func.count())
        .select_from(Assignment)
        .where(Assignment.organization_id == organization_id)
    )
    if employee_id is not None:
        query = query.where(Assignment.employee_id == employee_id)
        count_query = count_query.where(Assignment.employee_id == employee_id)
    total = (await session.execute(count_query)).scalar_one()
    result = await session.execute(
        query.order_by(Assignment.created_at, Assignment.id).limit(limit).offset(offset)
    )
    return list(result.scalars()), total


async def get_assignment(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    assignment_id: uuid.UUID,
    employee_id: uuid.UUID | None = None,
) -> Assignment:
    assignment = await session.get(Assignment, assignment_id)
    if assignment is None or assignment.organization_id != organization_id:
        raise NotFoundError("Assignment not found")
    if employee_id is not None and assignment.employee_id != employee_id:
        raise NotFoundError("Assignment not found")
    return assignment
