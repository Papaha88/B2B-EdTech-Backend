"""Assignments (lesson/course → employees/departments) and the linear lesson player."""

import math
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.audit import record_action
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError, field_error
from app.core.events import emit_event
from app.core.permissions import CurrentUser, get_department, get_workspace_access, require_permission
from app.db.base import AssignmentStatus, AttemptStatus, DepartmentStatus, LessonStatus, UserStatus, utcnow
from app.db.models import (
    Assignment,
    Attempt,
    AttemptAnswer,
    Block,
    Course,
    Department,
    DepartmentMembership,
    Lesson,
    LessonVersion,
    Organization,
    ProjectLearning,
    ProjectMember,
    User,
)
from app.domains.calendar import learning as calendar_learning
from app.domains.departments.memberships import lock_organization
from app.domains.lessons.blocks import check_answer, is_question, strip_answer_keys
from app.domains.notifications.email import enqueue_email

MAX_EMPLOYEES_PER_REQUEST = 500


@dataclass(slots=True)
class Target:
    user: User
    source_department_id: uuid.UUID | None


def _err(exc_cls: type[Any], code: str, detail: str, field: str) -> Any:
    return exc_cls(detail, errors=[field_error(field, code, detail)])


async def _assignable_lesson(session: AsyncSession, user: CurrentUser, lesson: Lesson) -> None:
    if lesson.organization_id != user.organization_id:
        if lesson.workspace_id is None:
            raise NotFoundError("Lesson not found")
        try:
            await get_workspace_access(session, user.organization_id, lesson.workspace_id, "assign")
        except NotFoundError:
            raise NotFoundError("Lesson not found") from None
    if lesson.status != LessonStatus.published or lesson.current_version_id is None:
        raise _err(ValidationError, "LESSON_NOT_PUBLISHED", "Lesson is not published", "lesson_id")
    version = await session.get(LessonVersion, lesson.current_version_id)
    if version is None or version.status != LessonStatus.published:
        raise _err(ValidationError, "LESSON_NOT_PUBLISHED", "Lesson is not published", "lesson_id")


async def resolve_targets(
    session: AsyncSession,
    user: CurrentUser,
    employee_ids: list[uuid.UUID] | None,
    department_ids: list[uuid.UUID] | None,
) -> list[Target]:
    org_id = user.organization_id
    if employee_ids:
        employee_ids = list(dict.fromkeys(employee_ids))
        employee_organizations = set(
            await session.scalars(select(User.organization_id).where(User.id.in_(employee_ids)))
        )
        if employee_organizations != {org_id}:
            raise NotFoundError("Employee not found")
    if employee_ids:
        unique_ids = list(dict.fromkeys(employee_ids))
        users = {
            u.id: u
            for u in await session.scalars(
                select(User).where(User.organization_id == org_id, User.id.in_(unique_ids))
            )
        }
        missing = [i for i in unique_ids if i not in users]
        if missing:
            raise NotFoundError(
                "Employee not found",
                errors=[field_error("employee_ids", "EMPLOYEE_NOT_FOUND", str(i)) for i in missing],
            )
        inactive = [i for i in unique_ids if users[i].status != UserStatus.active]
        if inactive:
            raise ValidationError(
                "Employee is not active",
                errors=[field_error("employee_ids", "EMPLOYEE_NOT_ACTIVE", str(i)) for i in inactive],
            )
        return [Target(users[i], None) for i in unique_ids]

    departments: list[Department] = []
    for dept_id in dict.fromkeys(department_ids or []):
        dept = await get_department(session, org_id, dept_id)
        if dept.status != DepartmentStatus.active:
            raise _err(ConflictError, "DEPARTMENT_ARCHIVED", "Department is archived", "department_ids")
        departments.append(dept)
    targets: dict[uuid.UUID, Target] = {}
    for dept in sorted(departments, key=lambda d: d.depth):  # deeper departments override the source
        subtree_ids = select(Department.id).where(
            Department.organization_id == org_id, Department.path.startswith(dept.path)
        )
        rows = await session.scalars(
            select(User)
            .outerjoin(DepartmentMembership, DepartmentMembership.user_id == User.id)
            .where(
                User.organization_id == org_id,
                User.status == UserStatus.active,
                (User.department_id.in_(subtree_ids))
                | (
                    (DepartmentMembership.organization_id == org_id)
                    & DepartmentMembership.department_id.in_(subtree_ids)
                ),
            )
            .distinct()
        )
        for u in rows:
            targets[u.id] = Target(u, dept.id)
    if not targets:
        raise _err(
            ValidationError,
            "NO_ACTIVE_EMPLOYEES",
            "No active employees in the selected departments",
            "department_ids",
        )
    if len(targets) > MAX_EMPLOYEES_PER_REQUEST:
        raise _err(
            ValidationError, "TOO_MANY_EMPLOYEES", "Too many employees for one request", "department_ids"
        )
    return list(targets.values())


async def _create_for_lesson(
    session: AsyncSession,
    user: CurrentUser,
    lesson: Lesson,
    targets: list[Target],
    *,
    due_at: datetime | None,
    is_required: bool,
    course: Course | None,
    org_name: str,
    send_emails: bool,
) -> list[Assignment]:
    existing = set(
        await session.scalars(
            select(Assignment.employee_id).where(
                Assignment.lesson_id == lesson.id,
                Assignment.lesson_version_id == lesson.current_version_id,
                Assignment.employee_id.in_([t.user.id for t in targets]),
            )
        )
    )
    created: list[Assignment] = []
    for target in targets:
        if target.user.id in existing:
            continue
        assignment = Assignment(
            id=uuid.uuid4(),
            organization_id=user.organization_id,
            employee_id=target.user.id,
            lesson_id=lesson.id,
            lesson_version_id=lesson.current_version_id,
            course_id=course.id if course else None,
            source_department_id=target.source_department_id,
            assigned_by=user.id,
            due_at=due_at,
            is_required=is_required,
            status=AssignmentStatus.assigned,
        )
        session.add(assignment)
        created.append(assignment)
    await session.flush()
    # every assignment with a due date gets its all-day deadline in the employee's calendar
    await calendar_learning.on_assignments_created(session, created, get_settings())
    for assignment, target in ((a, next(t for t in targets if t.user.id == a.employee_id)) for a in created):
        department_id = target.source_department_id or target.user.department_id
        record_action(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            action="assignment.created",
            target_type="assignment",
            target_id=assignment.id,
            changes={"status": "assigned"},
            department_id=department_id,
            workspace_id=lesson.workspace_id,
            metadata={"lesson_id": lesson.id, "employee_id": target.user.id},
            extra_department_ids=[target.user.department_id],
        )
        emit_event(
            session,
            "assignment.created",
            aggregate_type="assignment",
            aggregate_id=assignment.id,
            actor_id=user.id,
            organization_id=user.organization_id,
            workspace_id=lesson.workspace_id,
            department_id=department_id,
            payload={
                "lesson_id": lesson.id,
                "course_id": course.id if course else None,
                "employee_id": target.user.id,
                "is_required": assignment.is_required,
                "source_department_id": target.source_department_id,
            },
        )
        if send_emails:
            await enqueue_email(
                session,
                recipient=target.user.email,
                template="assignment_created",
                values={
                    "employee_first_name": target.user.first_name,
                    "organization_name": org_name,
                    "lesson_title": lesson.title,
                    "due_at": due_at.isoformat() if due_at else "—",
                    "is_required": "yes" if is_required else "no",
                },
                organization_id=user.organization_id,
                actor_id=user.id,
            )
    return created


async def create_assignments(
    session: AsyncSession, user: CurrentUser, data: Any, *, project_id: uuid.UUID | None = None
) -> list[Assignment]:
    if (data.lesson_id is None) == (data.course_id is None):
        raise ValidationError(
            "Exactly one of lesson_id or course_id is required",
            errors=[field_error("lesson_id", "EXACTLY_ONE_REQUIRED")],
        )
    if (not data.employee_ids) == (not data.department_ids):
        raise ValidationError(
            "Exactly one of employee_ids or department_ids is required",
            errors=[field_error("employee_ids", "EXACTLY_ONE_REQUIRED")],
        )
    lesson: Lesson | None = None
    course: Course | None = None
    if data.lesson_id:
        lesson = await session.get(Lesson, data.lesson_id)
        if lesson is None:
            raise NotFoundError("Lesson not found")
        workspace_id = lesson.workspace_id
    else:
        course = await session.get(Course, data.course_id)
        if course is None:
            raise NotFoundError("Course not found")
        if course.organization_id != user.organization_id:
            if course.workspace_id is None:
                raise NotFoundError("Course not found")
            try:
                await get_workspace_access(session, user.organization_id, course.workspace_id, "assign")
            except NotFoundError:
                raise NotFoundError("Course not found") from None
        workspace_id = course.workspace_id

    project_row = None
    if project_id is not None:
        from app.domains.projects import service as project_service

        project_row = await project_service.project(session, user, project_id, manage=True)
    if not user.is_admin and project_row is None:
        if data.employee_ids:
            raise ForbiddenError("Only administrators can assign to individual employees")
        for dept_id in data.department_ids:
            await require_permission(
                session,
                user,
                "assignments:create:department",
                department_id=dept_id,
                workspace_id=workspace_id,
            )

    if lesson is not None:
        await _assignable_lesson(session, user, lesson)
    targets = await resolve_targets(session, user, data.employee_ids, data.department_ids)
    if project_row is not None:
        allowed = set(
            await session.scalars(
                select(ProjectMember.user_id).where(ProjectMember.project_id == project_row.id)
            )
        )
        if any(target.user.id not in allowed for target in targets):
            raise ValidationError.single(
                "employee_ids", "PROJECT_MEMBER_REQUIRED", "All learners must be project participants"
            )
        if lesson is not None and lesson.organization_id != user.organization_id:
            raise NotFoundError("Lesson not found")
        if course is not None and course.organization_id != user.organization_id:
            raise NotFoundError("Course not found")
    org_name = (
        await session.scalar(select(Organization.name).where(Organization.id == user.organization_id)) or ""
    )

    if lesson is not None:
        created = await _create_for_lesson(
            session,
            user,
            lesson,
            targets,
            due_at=data.due_at,
            is_required=data.is_required,
            course=None,
            org_name=org_name,
            send_emails=True,
        )
        if project_row is not None:
            session.add_all([ProjectLearning(project_id=project_row.id, assignment_id=a.id) for a in created])
            await session.flush()
        return created

    assert course is not None
    lessons = list(
        await session.scalars(
            select(Lesson)
            .where(
                Lesson.course_id == course.id,
                Lesson.status == LessonStatus.published,
                Lesson.current_version_id.is_not(None),
            )
            .order_by(Lesson.created_at, Lesson.id)
        )
    )
    if not lessons:
        raise _err(ValidationError, "NO_PUBLISHED_LESSONS", "Course has no published lessons", "course_id")
    created: list[Assignment] = []
    for course_lesson in lessons:
        created += await _create_for_lesson(
            session,
            user,
            course_lesson,
            targets,
            due_at=data.due_at,
            is_required=data.is_required,
            course=course,
            org_name=org_name,
            send_emails=False,
        )
    if project_row is not None:
        session.add_all([ProjectLearning(project_id=project_row.id, assignment_id=a.id) for a in created])
        await session.flush()
    emit_event(
        session,
        "course.assigned",
        aggregate_type="course",
        aggregate_id=course.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        workspace_id=course.workspace_id,
        payload={"course_id": course.id, "lesson_count": len(lessons), "assignment_count": len(created)},
    )
    recipients = {a.employee_id for a in created}
    for target in targets:
        if target.user.id in recipients:
            await enqueue_email(
                session,
                recipient=target.user.email,
                template="course_assigned",
                values={
                    "employee_first_name": target.user.first_name,
                    "organization_name": org_name,
                    "course_title": course.title,
                    "lesson_count": len(lessons),
                    "due_at": data.due_at.isoformat() if data.due_at else "—",
                },
                organization_id=user.organization_id,
                actor_id=user.id,
            )
    return created


async def get_assignment(session: AsyncSession, user: CurrentUser, assignment_id: uuid.UUID) -> Assignment:
    assignment = await session.scalar(
        select(Assignment).where(
            Assignment.id == assignment_id, Assignment.organization_id == user.organization_id
        )
    )
    if assignment is None:
        raise NotFoundError("Assignment not found")
    return assignment


async def _abandon_active_attempt(session: AsyncSession, assignment_id: uuid.UUID) -> None:
    await session.execute(
        update(Attempt)
        .where(Attempt.assignment_id == assignment_id, Attempt.status == AttemptStatus.in_progress)
        .values(status=AttemptStatus.abandoned)
    )


async def revoke_assignment(session: AsyncSession, user: CurrentUser, assignment_id: uuid.UUID) -> Assignment:
    assignment = await get_assignment(session, user, assignment_id)
    if assignment.status == AssignmentStatus.revoked:
        return assignment
    if assignment.status == AssignmentStatus.completed:
        raise _err(
            ConflictError, "ASSIGNMENT_COMPLETED", "Completed assignment cannot be revoked", "assignment_id"
        )
    old = assignment.status
    await _abandon_active_attempt(session, assignment.id)
    assignment.status = AssignmentStatus.revoked
    await session.flush()
    await calendar_learning.on_assignment_revoked(session, user, assignment, get_settings())
    employee_dept = await session.scalar(select(User.department_id).where(User.id == assignment.employee_id))
    record_action(
        session,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="assignment.revoked",
        target_type="assignment",
        target_id=assignment.id,
        changes={"status": {"before": old, "after": "revoked"}},
        department_id=employee_dept,
    )
    emit_event(
        session,
        "assignment.revoked",
        aggregate_type="assignment",
        aggregate_id=assignment.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        department_id=employee_dept,
        payload={"lesson_id": assignment.lesson_id, "employee_id": assignment.employee_id},
    )
    return assignment


async def revoke_department_membership_assignments(
    session: AsyncSession, employee_id: uuid.UUID, department_id: uuid.UUID
) -> int:
    """Revoke unfinished work issued from a department after membership removal."""
    employee = await session.get(User, employee_id)
    if employee is None:
        return 0
    await lock_organization(session, employee.organization_id)
    assignments = list(
        await session.scalars(
            select(Assignment)
            .where(
                Assignment.employee_id == employee_id,
                Assignment.organization_id == employee.organization_id,
                Assignment.source_department_id == department_id,
                Assignment.status.in_((AssignmentStatus.assigned, AssignmentStatus.in_progress)),
            )
            .with_for_update()
        )
    )
    if not assignments:
        return 0
    current_user = CurrentUser(
        id=employee_id,
        organization_id=employee.organization_id,
        email=employee.email,
        first_name=employee.first_name,
        last_name=employee.last_name,
        role_code=employee.role_code,
        department_id=employee.department_id,
    )
    for assignment in assignments:
        old_status = assignment.status
        await _abandon_active_attempt(session, assignment.id)
        assignment.status = AssignmentStatus.revoked
        await session.flush()
        await calendar_learning.on_assignment_revoked(session, current_user, assignment, get_settings())
        record_action(
            session,
            organization_id=assignment.organization_id,
            actor_id=None,
            action="assignment.revoked",
            target_type="assignment",
            target_id=assignment.id,
            changes={"status": {"before": old_status, "after": AssignmentStatus.revoked}},
            department_id=department_id,
            metadata={"employee_id": employee_id, "reason": "department_membership_removed"},
            actor_type="system",
        )
        emit_event(
            session,
            "assignment.revoked",
            aggregate_type="assignment",
            aggregate_id=assignment.id,
            actor_id=None,
            organization_id=assignment.organization_id,
            department_id=department_id,
            payload={"lesson_id": assignment.lesson_id, "employee_id": employee_id},
        )
    return len(assignments)


# ------------------------------------------------------------------ player


async def start_attempt(session: AsyncSession, user: CurrentUser, assignment_id: uuid.UUID) -> Attempt:
    assignment = await session.scalar(
        select(Assignment)
        .where(Assignment.id == assignment_id, Assignment.organization_id == user.organization_id)
        .with_for_update()
    )
    if assignment is None or not (assignment.employee_id == user.id or user.is_admin):
        raise NotFoundError("Assignment not found")
    attempts = list(
        await session.scalars(
            select(Attempt).where(Attempt.assignment_id == assignment.id).order_by(Attempt.started_at.desc())
        )
    )
    for status in (AttemptStatus.in_progress, AttemptStatus.completed):
        found = next((a for a in attempts if a.status == status), None)
        if found is not None:
            return found
    if assignment.status in (AssignmentStatus.revoked, AssignmentStatus.expired):
        raise ConflictError(f"Assignment is {assignment.status.value}")
    attempt = Attempt(
        id=uuid.uuid4(),
        assignment_id=assignment.id,
        employee_id=assignment.employee_id,
        lesson_version_id=assignment.lesson_version_id,
        status=AttemptStatus.in_progress,
        progress_percent=0,
        started_at=utcnow(),
    )
    session.add(attempt)
    assignment.status = AssignmentStatus.in_progress
    await session.flush()
    emit_event(
        session,
        "attempt.started",
        aggregate_type="attempt",
        aggregate_id=attempt.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        payload={
            "assignment_id": assignment.id,
            "employee_id": assignment.employee_id,
            "lesson_id": assignment.lesson_id,
        },
    )
    return attempt


async def load_attempt(
    session: AsyncSession, user: CurrentUser, attempt_id: uuid.UUID, *, lock: bool = True
) -> Attempt:
    stmt = (
        select(Attempt)
        .join(Assignment, Assignment.id == Attempt.assignment_id)
        .where(Attempt.id == attempt_id, Assignment.organization_id == user.organization_id)
    )
    if lock:
        stmt = stmt.with_for_update(of=Attempt)
    attempt = await session.scalar(stmt)
    if attempt is None or not (attempt.employee_id == user.id or user.is_admin):
        raise NotFoundError("Attempt not found")
    return attempt


@dataclass(slots=True)
class PlayerState:
    version: LessonVersion
    blocks: list[Block]
    answers: dict[uuid.UUID, AttemptAnswer]

    def next_block(self) -> Block | None:
        if self.version.retry_on_incorrect:
            for block in self.blocks:
                answer = self.answers.get(block.id)
                if answer is not None and is_question(block.type) and answer.is_correct is False:
                    return block
        return self.first_unanswered()

    def first_unanswered(self) -> Block | None:
        return next((b for b in self.blocks if b.id not in self.answers), None)


async def player_state(session: AsyncSession, attempt: Attempt) -> PlayerState:
    version = await session.get(LessonVersion, attempt.lesson_version_id)
    assert version is not None
    blocks = list(
        await session.scalars(
            select(Block).where(Block.lesson_version_id == version.id).order_by(Block.position, Block.id)
        )
    )
    answers = {
        a.block_id: a
        for a in await session.scalars(select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt.id))
    }
    return PlayerState(version, blocks, answers)


def _require_in_progress(attempt: Attempt) -> None:
    if attempt.status != AttemptStatus.in_progress:
        raise ConflictError("Attempt is not in progress")


async def next_block(session: AsyncSession, user: CurrentUser, attempt_id: uuid.UUID) -> dict[str, Any]:
    attempt = await load_attempt(session, user, attempt_id, lock=False)
    _require_in_progress(attempt)
    state = await player_state(session, attempt)
    block = state.next_block()
    if block is None:
        return {"ready_to_complete": True}
    return {
        "block_id": block.id,
        "type": block.type,
        "position": block.position,
        "payload": strip_answer_keys(block.payload),
        "total_blocks": len(state.blocks),
    }


async def submit_answer(
    session: AsyncSession,
    user: CurrentUser,
    attempt_id: uuid.UUID,
    block_id: uuid.UUID,
    answer_payload: dict[str, Any],
    idempotency_key: str,
) -> dict[str, Any]:
    attempt = await load_attempt(session, user, attempt_id)
    _require_in_progress(attempt)
    state = await player_state(session, attempt)

    duplicate = next((a for a in state.answers.values() if a.idempotency_key == idempotency_key), None)
    if duplicate is not None:
        if duplicate.block_id != block_id or duplicate.answer_payload != answer_payload:
            raise ConflictError("Idempotency key was already used for a different answer")
        return {
            "answer_id": duplicate.id,
            "is_correct": duplicate.is_correct,
            "duplicate": True,
            "retried": False,
        }

    block = next((b for b in state.blocks if b.id == block_id), None)
    if block is None:
        raise NotFoundError("Block not found in this attempt")
    is_correct = check_answer(block.type, block.payload, answer_payload)
    previous = state.answers.get(block.id)
    retried = False
    now = utcnow()
    if previous is not None:
        if not (
            state.version.retry_on_incorrect and is_question(block.type) and previous.is_correct is False
        ):
            raise ConflictError("Block is already answered")
        previous.answer_payload = answer_payload
        previous.is_correct = is_correct
        previous.answered_at = now
        previous.idempotency_key = idempotency_key
        answer = previous
        retried = True
    else:
        first = state.first_unanswered()
        if first is None or first.id != block.id:
            raise ConflictError("Blocks must be answered in order")
        answer = AttemptAnswer(
            id=uuid.uuid4(),
            attempt_id=attempt.id,
            block_id=block.id,
            answer_payload=answer_payload,
            is_correct=is_correct,
            answered_at=now,
            idempotency_key=idempotency_key,
        )
        session.add(answer)
        state.answers[block.id] = answer
    total = len(state.blocks)
    attempt.progress_percent = math.floor(len(state.answers) / total * 100) if total else 100
    await session.flush()
    emit_event(
        session,
        "attempt.answer_submitted",
        aggregate_type="attempt",
        aggregate_id=attempt.id,
        actor_id=user.id,
        organization_id=user.organization_id,
        payload={
            "block_id": block.id,
            "block_type": block.type,
            "is_correct": is_correct,
            "retried": retried,
        },
    )
    return {"answer_id": answer.id, "is_correct": is_correct, "duplicate": False, "retried": retried}


async def complete_attempt(session: AsyncSession, user: CurrentUser, attempt_id: uuid.UUID) -> Attempt:
    attempt = await load_attempt(session, user, attempt_id)
    if attempt.status == AttemptStatus.completed:
        return attempt
    _require_in_progress(attempt)
    state = await player_state(session, attempt)
    if state.first_unanswered() is not None:
        raise ConflictError("All blocks must be answered before completing")
    questions = [b for b in state.blocks if is_question(b.type)]
    correct = sum(1 for b in questions if state.answers[b.id].is_correct)
    attempt.score_percent = math.floor(correct / len(questions) * 100) if questions else None
    attempt.progress_percent = 100
    attempt.status = AttemptStatus.completed
    attempt.completed_at = utcnow()
    assignment = await session.get(Assignment, attempt.assignment_id, with_for_update=True)
    assert assignment is not None
    assignment.status = AssignmentStatus.completed
    assignment.completed_at = attempt.completed_at
    await session.flush()
    employee_dept = await session.scalar(select(User.department_id).where(User.id == attempt.employee_id))
    emit_event(
        session,
        "attempt.completed",
        aggregate_type="attempt",
        aggregate_id=attempt.id,
        actor_id=attempt.employee_id,
        organization_id=user.organization_id,
        department_id=employee_dept,
        payload={
            "assignment_id": assignment.id,
            "employee_id": attempt.employee_id,
            "lesson_id": assignment.lesson_id,
            "score_percent": attempt.score_percent,
            "progress_percent": attempt.progress_percent,
        },
    )
    return attempt


async def attempt_review(session: AsyncSession, user: CurrentUser, attempt_id: uuid.UUID) -> dict[str, Any]:
    attempt = await load_attempt(session, user, attempt_id, lock=False)
    if attempt.status != AttemptStatus.completed:
        raise ConflictError("Attempt is not completed")
    state = await player_state(session, attempt)
    blocks = []
    for block in state.blocks:
        answer = state.answers.get(block.id)
        blocks.append(
            {
                "block_id": block.id,
                "type": block.type,
                "position": block.position,
                "payload": block.payload,
                "answer": {
                    "answer_payload": answer.answer_payload,
                    "is_correct": answer.is_correct,
                    "answered_at": answer.answered_at,
                }
                if answer
                else None,
            }
        )
    return {
        "attempt_id": attempt.id,
        "assignment_id": attempt.assignment_id,
        "status": attempt.status,
        "score_percent": attempt.score_percent,
        "progress_percent": attempt.progress_percent,
        "started_at": attempt.started_at,
        "completed_at": attempt.completed_at,
        "lesson_version_id": attempt.lesson_version_id,
        "blocks": blocks,
    }


async def expire_overdue(session: AsyncSession) -> int:
    """Worker: overdue assigned/in_progress assignments -> expired (active attempt -> abandoned)."""
    now = utcnow()
    rows = list(
        await session.scalars(
            select(Assignment)
            .where(
                Assignment.due_at.is_not(None),
                Assignment.due_at < now,
                Assignment.status.in_([AssignmentStatus.assigned, AssignmentStatus.in_progress]),
            )
            .limit(500)
            .with_for_update(skip_locked=True)
        )
    )
    for assignment in rows:
        await _abandon_active_attempt(session, assignment.id)
        assignment.status = AssignmentStatus.expired
        emit_event(
            session,
            "assignment.expired",
            aggregate_type="assignment",
            aggregate_id=assignment.id,
            organization_id=assignment.organization_id,
            payload={"lesson_id": assignment.lesson_id, "employee_id": assignment.employee_id},
        )
    return len(rows)
