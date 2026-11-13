"""Assignment lifecycle and access rules."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import DepartmentArchivedError, NotFoundError, ValidationError
from app.assignments.models import Assignment
from app.departments.models import Department
from app.events.outbox import emit_event
from app.lessons.models import Course, Lesson
from app.notifications.service import enqueue_email
from app.organizations.service import get_workspace_access
from app.users.models import User
from app.organizations.models import Organization

MAX_ASSIGNED_EMPLOYEES = 500


async def _expand_departments(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    department_ids: list[uuid.UUID],
) -> tuple[dict[uuid.UUID, User], dict[uuid.UUID, str]]:
    """Expand departments into active subtree employees (snapshot semantics).

    Returns (employee_id -> employee, employee_id -> employee department path);
    the source department per employee is the deepest selected department
    whose path prefixes the employee's department path.
    """
    unique_ids = list(dict.fromkeys(department_ids))
    if not unique_ids:
        raise ValidationError(
            "At least one department is required",
            errors=[{"field": "department_ids", "code": "REQUIRED_FIELD_MISSING"}],
        )
    departments = list(
        (
            await session.execute(
                select(Department).where(
                    Department.organization_id == organization_id,
                    Department.id.in_(unique_ids),
                )
            )
        ).scalars()
    )
    if len(departments) != len(unique_ids):
        raise NotFoundError("Department not found")
    archived = [d for d in departments if d.status != "active"]
    if archived:
        raise DepartmentArchivedError("Department is archived")

    prefix_condition = or_(*[Department.path.like(d.path + "%") for d in departments])
    rows = (
        await session.execute(
            select(User, Department.path)
            .join(Department, User.department_id == Department.id)
            .where(
                User.organization_id == organization_id,
                User.status == "active",
                prefix_condition,
            )
        )
    ).all()
    expanded: dict[uuid.UUID, User] = {}
    employee_paths: dict[uuid.UUID, str] = {}
    for employee, employee_department_path in rows:
        expanded[employee.id] = employee
        employee_paths[employee.id] = employee_department_path
    if not expanded:
        raise ValidationError(
            "Selected departments have no active employees",
            errors=[{"field": "department_ids", "code": "NO_ACTIVE_EMPLOYEES"}],
        )
    if len(expanded) > MAX_ASSIGNED_EMPLOYEES:
        raise ValidationError(
            f"Departments expand to more than {MAX_ASSIGNED_EMPLOYEES} employees; "
            "split the assignment across child departments",
            errors=[{"field": "department_ids", "code": "TOO_MANY_EMPLOYEES"}],
        )
    return expanded, employee_paths


async def create_assignments(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    lesson_id: uuid.UUID | None = None,
    course_id: uuid.UUID | None = None,
    employee_ids: list[uuid.UUID] | None = None,
    department_ids: list[uuid.UUID] | None = None,
    due_at: datetime | None,
    is_required: bool,
    _send_email: bool = True,
) -> list[Assignment]:
    """Assign a published lesson version to employees transactionally.

    ``department_ids`` expands into a snapshot of active subtree employees at
    creation time; later department moves do not change the assignment.
    """
    if (lesson_id is None) == (course_id is None):
        raise ValidationError(
            "Exactly one of lesson_id or course_id must be provided",
            errors=[{"field": "lesson_id", "code": "INVALID_TARGET"}],
        )
    if course_id is not None:
        course_result = await session.execute(
            select(Course).where(
                Course.id == course_id, Course.organization_id == organization_id
            )
        )
        course = course_result.scalar_one_or_none()
        if course is None:
            raise NotFoundError("Course not found")
        if course.workspace_id is not None:
            await get_workspace_access(session, organization_id=organization_id, workspace_id=course.workspace_id, permission="can_assign")
        lesson_result = await session.execute(
            select(Lesson)
            .where(
                Lesson.course_id == course.id,
                Lesson.organization_id == organization_id,
                Lesson.status == "published",
                Lesson.current_version_id.is_not(None),
            )
            .order_by(Lesson.created_at, Lesson.id)
        )
        lessons = list(lesson_result.scalars())
        if not lessons:
            raise ValidationError(
                "Course has no published lessons",
                errors=[{"field": "course_id", "code": "NO_PUBLISHED_LESSONS"}],
            )
        if department_ids:
            await _expand_departments(
                session, organization_id=organization_id, department_ids=department_ids
            )
        if employee_ids:
            employees_result = await session.execute(
                select(User).where(
                    User.organization_id == organization_id,
                    User.id.in_(employee_ids),
                )
            )
            employees = {employee.id: employee for employee in employees_result.scalars()}
            if set(employee_ids) - set(employees):
                raise ValidationError(
                    "Some employees were not found in this organization",
                    errors=[{"field": "employee_ids", "code": "EMPLOYEE_NOT_FOUND"}],
                )
            if any(employee.status != "active" for employee in employees.values()):
                raise ValidationError(
                    "Some employees are not active",
                    errors=[{"field": "employee_ids", "code": "EMPLOYEE_NOT_ACTIVE"}],
                )
        created: list[Assignment] = []
        for lesson in lessons:
            created.extend(
                await create_assignments(
                    session,
                    organization_id=organization_id,
                    actor_id=actor_id,
                    lesson_id=lesson.id,
                    employee_ids=employee_ids,
                    department_ids=department_ids,
                    due_at=due_at,
                    is_required=is_required,
                    _send_email=False,
                )
            )
        if created:
            await emit_event(
                session,
                event_type="course.assigned",
                aggregate_type="course",
                aggregate_id=course.id,
                actor_id=actor_id,
                organization_id=organization_id,
                payload={"lesson_count": len(lessons), "assignment_count": len(created)},
            )
            assignment_ids = {item.employee_id for item in created}
            employees_for_email = (
                await session.execute(select(User).where(User.id.in_(assignment_ids)))
            ).scalars()
            for employee in employees_for_email:
                await enqueue_email(
                    session,
                    recipient_email=employee.email,
                    template="course_assigned",
                    payload={
                        "first_name": employee.first_name,
                        "course_title": course.title,
                        "lesson_count": str(len(lessons)),
                        "due_at": str(due_at or "no deadline"),
                        "is_required": "yes" if is_required else "no",
                    },
                    organization_id=organization_id,
                )
        return created

    lesson = await session.get(Lesson, lesson_id)
    if lesson is None or lesson.organization_id != organization_id:
        raise NotFoundError("Lesson not found")
    if lesson.workspace_id is not None:
        await get_workspace_access(session, organization_id=organization_id, workspace_id=lesson.workspace_id, permission="can_assign")
    if lesson.status != "published" or lesson.current_version_id is None:
        raise ValidationError(
            "Only published lessons can be assigned",
            errors=[{"field": "lesson_id", "code": "LESSON_NOT_PUBLISHED"}],
        )

    source_department_by_employee: dict[uuid.UUID, uuid.UUID] = {}
    if department_ids:
        expanded, employee_paths = await _expand_departments(
            session, organization_id=organization_id, department_ids=department_ids
        )
        employee_ids = list(expanded.keys())
        selected = list(
            (
                await session.execute(
                    select(Department).where(
                        Department.organization_id == organization_id,
                        Department.id.in_(department_ids),
                    )
                )
            ).scalars()
        )
        for employee_id, employee_path in employee_paths.items():
            # Deepest selected department that prefixes the employee's path
            matches = [d for d in selected if employee_path.startswith(d.path)]
            if matches:
                source_department_by_employee[employee_id] = max(
                    matches, key=lambda d: d.depth
                ).id

    if not employee_ids and not department_ids:
        # Direct service calls (non-DTO) must not reach the queries below
        raise ValidationError(
            "Either employee_ids or department_ids must be provided",
            errors=[{"field": "employee_ids", "code": "REQUIRED_FIELD_MISSING"}],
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
        from app.audit.service import record_action
        await record_action(session, organization_id=organization_id, actor_id=actor_id, action="assignment.created", target_type="assignment", target_id=assignment.id, changes={"status": assignment.status, "department_id": str(source_department_by_employee.get(employee_id)) if source_department_by_employee.get(employee_id) else None})
        created.append(assignment)

        if _send_email:
            await enqueue_email(
                session,
                recipient_email=employee.email,
                template="assignment_created",
                payload={
                    "first_name": employee.first_name,
                    "employee_first_name": employee.first_name,
                    "organization_name": (await session.get(Organization, organization_id)).name,
                    "lesson_title": lesson.title,
                    "due_at": str(due_at or "no deadline"),
                    "is_required": "yes" if is_required else "no",
                },
                organization_id=organization_id,
            )
        source_department_id = source_department_by_employee.get(employee_id) or employee.department_id
        await emit_event(
            session,
            event_type="assignment.created",
            aggregate_type="assignment",
            aggregate_id=assignment.id,
            actor_id=actor_id,
            organization_id=organization_id,
            department_id=source_department_id,
            payload={
                "lesson_id": str(lesson_id),
                "course_id": str(lesson.course_id) if lesson.course_id else None,
                "employee_id": str(employee_id),
                "is_required": is_required,
                **(
                    {"source_department_id": str(source_department_id)}
                    if source_department_id
                    else {}
                ),
            },
        )
    await session.flush()
    return created


async def revoke_assignment(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    assignment_id: uuid.UUID,
) -> Assignment:
    """Revoke (unassign) a lesson assignment from an employee.

    Only assignments not yet completed can be revoked. The attempt (if any)
    is marked abandoned. Event ``assignment.revoked`` notifies the employee
    through the in-app notification consumer.
    """
    assignment = await session.get(Assignment, assignment_id)
    if assignment is None or assignment.organization_id != organization_id:
        raise NotFoundError("Assignment not found")

    if assignment.status == "completed":
        raise ValidationError(
            "A completed assignment cannot be revoked",
            errors=[{"field": "assignment_id", "code": "ASSIGNMENT_COMPLETED"}],
        )
    if assignment.status == "revoked":
        return assignment  # idempotent

    # Mark the active attempt as abandoned (if any)
    from app.assignments.models import Attempt

    attempt_result = await session.execute(
        select(Attempt).where(
            Attempt.assignment_id == assignment_id,
            Attempt.status == "in_progress",
        )
    )
    attempt = attempt_result.scalar_one_or_none()
    if attempt is not None:
        from app.infrastructure.db.base import utcnow

        attempt.status = "abandoned"
        attempt.completed_at = utcnow()

    prior_status = assignment.status
    assignment.status = "revoked"

    from app.audit.service import record_action
    from app.lessons.models import Lesson

    lesson = await session.get(Lesson, assignment.lesson_id)

    await record_action(
        session,
        organization_id=organization_id,
        actor_id=actor_id,
        action="assignment.revoked",
        target_type="assignment",
        target_id=assignment_id,
        workspace_id=lesson.workspace_id if lesson else None,
        changes={"status": {"before": prior_status, "after": "revoked"}, "employee_id": str(assignment.employee_id)},
    )
    await emit_event(
        session,
        event_type="assignment.revoked",
        aggregate_type="assignment",
        aggregate_id=assignment.id,
        actor_id=actor_id,
        organization_id=organization_id,
        workspace_id=lesson.workspace_id if lesson else None,
        payload={
            "lesson_id": str(assignment.lesson_id),
            "employee_id": str(assignment.employee_id),
        },
    )
    await session.flush()
    return assignment


async def list_assignments(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    employee_id: uuid.UUID | None,
    limit: int,
    offset: int,
    department_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
) -> tuple[list[Assignment], int]:
    query = select(Assignment).where(Assignment.organization_id == organization_id)
    count_query = select(func.count()).select_from(Assignment).where(Assignment.organization_id == organization_id)
    if workspace_id is not None:
        query = query.join(Lesson, Assignment.lesson_id == Lesson.id).where(Lesson.workspace_id == workspace_id)
        count_query = count_query.join(Lesson, Assignment.lesson_id == Lesson.id).where(Lesson.workspace_id == workspace_id)
    if department_id is not None:
        department = await session.execute(select(Department).where(Department.id == department_id, Department.organization_id == organization_id))
        node = department.scalar_one_or_none()
        if node is None:
            raise NotFoundError("Department not found")
        query = query.join(User, Assignment.employee_id == User.id).join(Department, User.department_id == Department.id).where(Department.path.like(node.path + "%"))
        count_query = count_query.join(User, Assignment.employee_id == User.id).join(Department, User.department_id == Department.id).where(Department.path.like(node.path + "%"))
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
