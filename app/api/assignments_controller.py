"""Assignment and player (attempt) endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from litestar import Controller, get, post
from litestar.di import Provide
from litestar.params import Body, Parameter
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import NotFoundError
from app.api.dtos import (
    AnswerRequest,
    AnswerResponse,
    AssignmentResponse,
    AttemptResponse,
    AttemptReviewResponse,
    CreateAssignmentRequest,
    NextBlockResponse,
    PaginatedAssignments,
)
from app.lessons.models import Course, Lesson
from app.assignments.service import (
    create_assignments,
    get_assignment,
    list_assignments,
    revoke_assignment,
)
from app.attempts.service import (
    complete_attempt,
    get_next_block,
    review_attempt,
    start_or_continue_attempt,
    submit_answer,
)
from app.auth.guards import load_user, require_admin
from app.auth.permissions import check_permission, effective_roles
from app.infrastructure.db.engine import get_db_session
from app.users.models import User


class AssignmentsController(Controller):
    path = "/assignments"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["assignments"]

    @get()
    async def list(
        self,
        session: AsyncSession,
        user: User,
        employee_id: Annotated[uuid.UUID | None, Parameter()] = None,
        limit: Annotated[int, Parameter(ge=1, le=100)] = 20,
        offset: Annotated[int, Parameter(ge=0)] = 0,
        department_id: Annotated[uuid.UUID | None, Parameter()] = None,
        workspace_id: Annotated[uuid.UUID | None, Parameter()] = None,
    ) -> PaginatedAssignments:
        roles = await effective_roles(session, user)
        scoped_roles = {"department_manager", "observer"}.intersection(roles)
        target_employee = employee_id if "admin" in roles else (None if scoped_roles else user.id)
        if "admin" not in roles and scoped_roles:
            if "department_manager" in roles and department_id is not None:
                await check_permission(session, user, "assignments:read:department", department_id=department_id)
            elif "observer" in roles:
                if workspace_id is None:
                    from app.api.errors import AuthorizationError
                    raise AuthorizationError("A workspace scope is required")
                await check_permission(session, user, "assignments:read", workspace_id=workspace_id)
            else:
                from app.api.errors import AuthorizationError
                raise AuthorizationError("A department or workspace scope is required")
        assignments, total = await list_assignments(
            session,
            organization_id=user.organization_id,
            employee_id=target_employee,
            limit=limit,
            offset=offset,
            department_id=department_id if "admin" not in roles and "department_manager" in roles else None,
            workspace_id=workspace_id if "admin" not in roles and "observer" in roles else None,
        )
        return PaginatedAssignments(
            items=[AssignmentResponse.model_validate(a, from_attributes=True) for a in assignments],
            total=total,
            limit=limit,
            offset=offset,
        )

    @post()
    async def create(
        self,
        session: AsyncSession,
        user: User,
        data: Annotated[CreateAssignmentRequest, Body()],
    ) -> list[AssignmentResponse]:
        roles = await effective_roles(session, user)
        if "admin" not in roles:
            if not data.department_ids or data.employee_ids:
                from app.api.errors import AuthorizationError
                raise AuthorizationError("Delegated assignment creation requires department targets")
            assignment_workspace_id = None
            if data.lesson_id is not None:
                lesson = await session.get(Lesson, data.lesson_id)
                if lesson is None or lesson.organization_id != user.organization_id:
                    raise NotFoundError("Lesson not found")
                assignment_workspace_id = lesson.workspace_id
            elif data.course_id is not None:
                course = await session.get(Course, data.course_id)
                if course is None or course.organization_id != user.organization_id:
                    raise NotFoundError("Course not found")
                assignment_workspace_id = course.workspace_id
            for department_id in data.department_ids:
                await check_permission(session, user, "assignments:create:department", department_id=department_id, workspace_id=assignment_workspace_id)
        created = await create_assignments(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            lesson_id=data.lesson_id,
            course_id=data.course_id,
            employee_ids=data.employee_ids,
            department_ids=data.department_ids,
            due_at=data.due_at,
            is_required=data.is_required,
        )
        return [AssignmentResponse.model_validate(a, from_attributes=True) for a in created]

    @get("/{assignment_id:uuid}")
    async def get_one(
        self,
        session: AsyncSession,
        assignment_id: uuid.UUID,
        user: User,
    ) -> AssignmentResponse:
        roles = await effective_roles(session, user)
        if "admin" in roles:
            employee_filter = None
        elif "employee" in roles:
            employee_filter = user.id
        else:
            from app.api.errors import AuthorizationError
            raise AuthorizationError("Use the scoped assignments list")
        assignment = await get_assignment(session, organization_id=user.organization_id, assignment_id=assignment_id, employee_id=employee_filter)
        return AssignmentResponse.model_validate(assignment, from_attributes=True)

    @post("/{assignment_id:uuid}/revoke")
    async def revoke(
        self,
        session: AsyncSession,
        assignment_id: uuid.UUID,
        user: User,
    ) -> AssignmentResponse:
        """Revoke (unassign) a lesson from an employee. Admin only."""
        await require_admin(user, session)
        assignment = await revoke_assignment(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            assignment_id=assignment_id,
        )
        return AssignmentResponse.model_validate(assignment, from_attributes=True)

    @post("/{assignment_id:uuid}/attempts")
    async def start_attempt(
        self,
        session: AsyncSession,
        assignment_id: uuid.UUID,
        user: User,
    ) -> AttemptResponse:
        attempt = await start_or_continue_attempt(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            assignment_id=assignment_id,
            actor_is_admin=user.role_code == "admin",
        )
        return AttemptResponse.model_validate(attempt, from_attributes=True)


class AttemptsController(Controller):
    path = "/attempts"
    dependencies = {
        "session": Provide(get_db_session),
        "user": Provide(load_user),
    }
    tags = ["attempts"]

    @get("/{attempt_id:uuid}/next-block")
    async def next_block(
        self,
        session: AsyncSession,
        attempt_id: uuid.UUID,
        user: User,
    ) -> NextBlockResponse | dict:
        block = await get_next_block(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            attempt_id=attempt_id,
            actor_is_admin=user.role_code == "admin",
        )
        if block is None:
            return {"ready_to_complete": True}
        return NextBlockResponse(**block)

    @post("/{attempt_id:uuid}/answers")
    async def answer(
        self,
        session: AsyncSession,
        attempt_id: uuid.UUID,
        user: User,
        data: Annotated[AnswerRequest, Body()],
    ) -> AnswerResponse:
        result = await submit_answer(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            attempt_id=attempt_id,
            block_id=data.block_id,
            answer_payload=data.answer_payload,
            idempotency_key=data.idempotency_key,
            actor_is_admin=user.role_code == "admin",
        )
        return AnswerResponse(**result)

    @post("/{attempt_id:uuid}/complete")
    async def complete(
        self,
        session: AsyncSession,
        attempt_id: uuid.UUID,
        user: User,
    ) -> AttemptResponse:
        attempt = await complete_attempt(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            attempt_id=attempt_id,
            actor_is_admin=user.role_code == "admin",
        )
        return AttemptResponse.model_validate(attempt, from_attributes=True)

    @get("/{attempt_id:uuid}/review")
    async def review(
        self,
        session: AsyncSession,
        attempt_id: uuid.UUID,
        user: User,
    ) -> AttemptReviewResponse:
        review = await review_attempt(
            session,
            organization_id=user.organization_id,
            actor_id=user.id,
            attempt_id=attempt_id,
            actor_is_admin=user.role_code == "admin",
        )
        return AttemptReviewResponse(**review)
